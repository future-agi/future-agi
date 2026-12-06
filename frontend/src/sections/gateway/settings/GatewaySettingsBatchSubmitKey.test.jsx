import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import userEvent from "@testing-library/user-event";
import {
  MutationCache,
  QueryClient,
  QueryClientProvider,
} from "@tanstack/react-query";
import { handleError } from "src/utils/queryErrorHandler";
import GatewaySettingsSection from "./GatewaySettingsSection";
import {
  BATCH_DISCARD_LABEL,
  BATCH_NEW_KEY_CONFIRM_MESSAGE,
  BATCH_OUTCOME_UNKNOWN_EXPIRED_MESSAGE,
  BATCH_OUTCOME_UNKNOWN_MESSAGE,
} from "./hooks/batchSubmitOutcome";
import {
  batchSubmissionScope,
  clearAllBatchSubmissions,
  forgetBatchSubmissionsInMemory,
  loadBatchSubmission,
  saveBatchSubmission,
} from "./hooks/batchSubmissionStore";

const ORG = "org-1";
const USER = "user-1";

// The Batch Jobs dialog with the real submit hook: on the submit path only the
// API client is mocked, so these tests read the Idempotency-Key each attempt
// actually sends.
const { post, get, currentGateway, owner } = vi.hoisted(() => ({
  post: vi.fn(),
  // A tracked batch is polled; its status never matters here.
  get: vi.fn(() => new Promise(() => {})),
  // The gateway the page shows; a test switches it to another one.
  currentGateway: { id: "gateway-1" },
  // The page's organization and signed-in user; a test switches them.
  owner: { organizationId: "org-1", userId: "user-1" },
}));

// The two sources the submission's owner is read from, answering as the app's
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
  default: { post, get },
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

vi.mock("react-router-dom", async () => {
  const actual = await vi.importActual("react-router-dom");
  return {
    ...actual,
    useNavigate: () => vi.fn(),
    useParams: () => ({ tab: "batch-jobs" }),
  };
});

vi.mock("notistack", () => ({ enqueueSnackbar: vi.fn() }));

vi.mock("../hooks/useGatewayHealthCheck", () => ({
  useGatewayHealthCheck: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("../providers/hooks/useGatewayConfig", () => ({
  useGatewayConfig: () => ({ data: {}, isLoading: false }),
  useReloadConfig: () => ({ mutate: vi.fn(), isPending: false }),
}));

vi.mock("../context/useGatewayContext", () => ({
  useGatewayContext: () => ({
    gatewayId: currentGateway.id,
    isLoading: false,
    gateway: { id: currentGateway.id, name: "Gateway" },
  }),
}));

vi.mock("./OrgConfigSection", () => ({ default: () => null }));
vi.mock("./EmailAlertsCard", () => ({ default: () => null }));

const EDITED_REQUESTS = [
  { model: "m-edited", messages: [{ role: "user", content: "hi" }] },
];
const EDITED = JSON.stringify(EDITED_REQUESTS);
const ACCEPTED = {
  data: {
    status: true,
    result: { batch_id: "batch-1", status: "processing", total: 1 },
  },
};
const OUTCOME_UNKNOWN = {
  data: {
    status: true,
    result: { status: "outcome_unknown", idempotency_key: "server-echo" },
  },
};

function renderSection() {
  // Same app-wide mutation error handler as src/app.jsx.
  const client = new QueryClient({
    mutationCache: new MutationCache({ onError: handleError }),
    defaultOptions: { mutations: { retry: false }, queries: { retry: false } },
  });
  const tree = () => (
    <QueryClientProvider client={client}>
      <GatewaySettingsSection />
    </QueryClientProvider>
  );
  const view = render(tree());
  // Renders the same page again, with the same query client, after the test
  // switched currentGateway: the page moves to another gateway.
  view.rerenderSection = () => view.rerender(tree());
  return view;
}

// The store's scope for a gateway, by default under the test's organization
// and user.
const scopeOf = (gatewayId, organizationId = ORG, userId = USER) =>
  batchSubmissionScope(organizationId, userId, gatewayId);

// The submission the dialog keeps for a gateway across remounts.
const storedSubmission = (gatewayId = "gateway-1", organizationId, userId) =>
  loadBatchSubmission(scopeOf(gatewayId, organizationId, userId));

const sentUrls = () => post.mock.calls.map(([url]) => url);

const discardButton = () =>
  screen.getByRole("button", { name: BATCH_DISCARD_LABEL });

// Stubs the object the submission store reads, globalThis.sessionStorage, with
// one that refuses every access, as blocked or full storage does. Restored by
// vi.unstubAllGlobals().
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
    length: 0,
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

const SAMPLE_REQUESTS = [
  {
    model: "gpt-4o-mini",
    messages: [{ role: "user", content: "Say hello in one sentence." }],
  },
];

const openSubmitDialog = (user) =>
  user.click(screen.getAllByRole("button", { name: /submit batch job/i })[0]);

const sentKeys = () =>
  post.mock.calls.map(([, , config]) => config.headers["Idempotency-Key"]);

async function closeWithEscape() {
  fireEvent.keyDown(screen.getByRole("dialog"), { key: "Escape" });
  await waitFor(() =>
    expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
  );
}

// A closing MUI Dialog stays mounted through its exit transition, so a dialog
// still present right after Escape proves nothing. This tries a full close and
// expects it to fail: the dialog is still there after the whole time a close
// that went through takes to unmount it.
async function expectEscapeNotToClose() {
  await expect(closeWithEscape()).rejects.toThrow();
  expect(screen.getByRole("dialog")).toBeInTheDocument();
}

const cancelButton = () => screen.getByRole("button", { name: "Cancel" });

// The first post waits until the test answers it.
function deferFirstPost() {
  const pending = {};
  post.mockImplementationOnce(
    () =>
      new Promise((resolve, reject) => {
        pending.resolve = resolve;
        pending.reject = reject;
      }),
  );
  return pending;
}

beforeEach(() => {
  vi.clearAllMocks();
  currentGateway.id = "gateway-1";
  owner.organizationId = ORG;
  owner.userId = USER;
  // The dialog keeps a submission whose outcome is unknown in sessionStorage
  // and in the store's in-memory copy; each test starts without one.
  sessionStorage.clear();
  forgetBatchSubmissionsInMemory();
});

describe("Batch submit dialog Idempotency-Key", () => {
  it("cannot be closed while the submission is in flight", async () => {
    const first = deferFirstPost();
    const user = userEvent.setup();
    renderSection();
    await openSubmitDialog(user);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: EDITED } });

    await user.click(screen.getByRole("button", { name: "Submit" }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(cancelButton()).toBeDisabled());

    await expectEscapeNotToClose();
    expect(screen.getByRole("textbox")).toHaveValue(EDITED);

    first.resolve(OUTCOME_UNKNOWN);
    expect(
      await screen.findByText(BATCH_OUTCOME_UNKNOWN_MESSAGE),
    ).toBeInTheDocument();
    await waitFor(() => expect(cancelButton()).toBeEnabled());
    expect(screen.getByRole("dialog")).toBeInTheDocument();
  });

  it("keeps the key when closed after an in-flight submission answers outcome_unknown", async () => {
    const first = deferFirstPost();
    post.mockResolvedValueOnce(ACCEPTED);
    const user = userEvent.setup();
    renderSection();
    await openSubmitDialog(user);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: EDITED } });
    await user.click(screen.getByRole("button", { name: "Submit" }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(cancelButton()).toBeDisabled());

    // A close while the request is in flight is refused.
    await expectEscapeNotToClose();

    // The request then answers outcome_unknown; a close now keeps the key.
    first.resolve(OUTCOME_UNKNOWN);
    await screen.findByText(BATCH_OUTCOME_UNKNOWN_MESSAGE);
    await waitFor(() => expect(cancelButton()).toBeEnabled());
    await closeWithEscape();

    await openSubmitDialog(user);
    expect(screen.getByRole("textbox")).toHaveValue(EDITED);
    await user.click(screen.getByRole("button", { name: "Retry" }));

    await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
    const [sent, retry] = sentKeys();
    expect(sent).toBeTruthy();
    expect(retry).toBe(sent);
    expect(post.mock.calls[1][1]).toEqual(post.mock.calls[0][1]);
  });

  it("resends the same key after the dialog is closed on an unknown outcome and reopened", async () => {
    post.mockResolvedValueOnce(OUTCOME_UNKNOWN).mockResolvedValueOnce(ACCEPTED);
    const user = userEvent.setup();
    renderSection();
    await openSubmitDialog(user);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: EDITED } });
    await user.click(screen.getByRole("button", { name: "Submit" }));
    await screen.findByText(BATCH_OUTCOME_UNKNOWN_MESSAGE);

    await closeWithEscape();
    await openSubmitDialog(user);
    expect(screen.getByRole("textbox")).toHaveValue(EDITED);
    await user.click(screen.getByRole("button", { name: "Retry" }));

    await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
    const [first, retry] = sentKeys();
    expect(first).toBeTruthy();
    expect(retry).toBe(first);
    expect(post.mock.calls[1][1]).toEqual(post.mock.calls[0][1]);
  });

  it("resends the same key when a definite error follows an unknown outcome, even after a close", async () => {
    let refuse;
    post
      .mockRejectedValueOnce({ statusCode: 503, result: "Service unavailable" })
      .mockImplementationOnce(
        () =>
          new Promise((_, reject) => {
            refuse = reject;
          }),
      )
      .mockResolvedValueOnce(ACCEPTED);
    const user = userEvent.setup();
    renderSection();
    await openSubmitDialog(user);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: EDITED } });
    await user.click(screen.getByRole("button", { name: "Submit" }));
    await screen.findByText(BATCH_OUTCOME_UNKNOWN_MESSAGE);
    await user.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
    await waitFor(() => expect(cancelButton()).toBeDisabled());

    // The close comes only after the 422 has settled: the dialog went from
    // pending (Cancel disabled) back to idle (Cancel enabled, "Retry").
    refuse({ statusCode: 422, result: "Key used" });
    await waitFor(() => expect(cancelButton()).toBeEnabled());
    expect(screen.getByRole("button", { name: "Retry" })).toBeEnabled();
    await closeWithEscape();
    await openSubmitDialog(user);
    await user.click(screen.getByRole("button", { name: "Retry" }));

    await waitFor(() => expect(post).toHaveBeenCalledTimes(3));
    const [first, second, third] = sentKeys();
    expect(first).toBeTruthy();
    expect(second).toBe(first);
    expect(third).toBe(first);
  });

  it("sends a new key after Discard", async () => {
    post.mockResolvedValueOnce(OUTCOME_UNKNOWN).mockResolvedValueOnce(ACCEPTED);
    const user = userEvent.setup();
    renderSection();
    await openSubmitDialog(user);
    await user.click(screen.getByRole("button", { name: "Submit" }));
    await screen.findByText(BATCH_OUTCOME_UNKNOWN_MESSAGE);

    // The button itself says the earlier attempt may have run.
    expect(discardButton()).toHaveTextContent(/earlier attempt may have run/);
    await user.click(discardButton());
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    await openSubmitDialog(user);
    await user.click(screen.getByRole("button", { name: "Submit" }));

    await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
    const [first, second] = sentKeys();
    expect(second).toBeTruthy();
    expect(second).not.toBe(first);
  });

  // An organization switch clears the store before the reload that follows
  // (and for good when the switch fails after the clear); the page keeps its
  // organization meanwhile, and the open dialog its Retry state.
  it("sends nothing on Retry after clearAllBatchSubmissions under the open dialog, and starts a fresh form", async () => {
    post.mockResolvedValueOnce(OUTCOME_UNKNOWN).mockResolvedValueOnce(ACCEPTED);
    const user = userEvent.setup();
    renderSection();
    await openSubmitDialog(user);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: EDITED } });
    await user.click(screen.getByRole("button", { name: "Submit" }));
    await screen.findByText(BATCH_OUTCOME_UNKNOWN_MESSAGE);
    expect(storedSubmission()).toMatchObject({ requests: EDITED_REQUESTS });

    clearAllBatchSubmissions();
    await user.click(screen.getByRole("button", { name: "Retry" }));

    // Neither the old key nor the old requests went out, and nothing was
    // stored again.
    expect(post).toHaveBeenCalledTimes(1);
    expect(storedSubmission()).toBeNull();
    expect(
      screen.queryByText(BATCH_OUTCOME_UNKNOWN_MESSAGE),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("textbox")).not.toHaveAttribute("readonly");
    expect(JSON.parse(screen.getByRole("textbox").value)).toEqual(
      SAMPLE_REQUESTS,
    );

    // The next Submit is a new submission of the fresh form, with a new key.
    await user.click(screen.getByRole("button", { name: "Submit" }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
    const [first, second] = sentKeys();
    expect(second).toBeTruthy();
    expect(second).not.toBe(first);
    expect(post.mock.calls[1][1].requests).toEqual(SAMPLE_REQUESTS);
  });
});

// A tab switch, browser back/forward or a reload unmounts the Batch Jobs tab;
// unmounting the section and rendering it again (with a new query client, as
// after a reload) covers all of them.
describe("Batch submit dialog across a remount", () => {
  it("restores the Retry state, the form and the key after an outcome_unknown and a remount", async () => {
    post.mockResolvedValueOnce(OUTCOME_UNKNOWN).mockResolvedValueOnce(ACCEPTED);
    const user = userEvent.setup();
    const view = renderSection();
    await openSubmitDialog(user);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: EDITED } });
    fireEvent.change(screen.getByRole("slider"), { target: { value: "20" } });
    await user.click(screen.getByRole("button", { name: "Submit" }));
    await screen.findByText(BATCH_OUTCOME_UNKNOWN_MESSAGE);

    view.unmount();
    // As after a reload: only sessionStorage holds the submission.
    forgetBatchSubmissionsInMemory();
    renderSection();
    await openSubmitDialog(user);

    expect(screen.getByText(BATCH_OUTCOME_UNKNOWN_MESSAGE)).toBeInTheDocument();
    expect(JSON.parse(screen.getByRole("textbox").value)).toEqual(
      EDITED_REQUESTS,
    );
    expect(screen.getByText("Max Concurrency: 20")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Retry" }));

    await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
    const [first, retry] = sentKeys();
    expect(first).toBeTruthy();
    expect(retry).toBe(first);
    expect(post.mock.calls[0][1]).toEqual({
      requests: EDITED_REQUESTS,
      max_concurrency: 20,
    });
    expect(post.mock.calls[1][1]).toEqual(post.mock.calls[0][1]);
  });

  it("clears the stored submission after a success", async () => {
    post
      .mockResolvedValueOnce(OUTCOME_UNKNOWN)
      .mockResolvedValueOnce(ACCEPTED)
      .mockResolvedValueOnce(ACCEPTED);
    const user = userEvent.setup();
    const view = renderSection();
    await openSubmitDialog(user);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: EDITED } });
    await user.click(screen.getByRole("button", { name: "Submit" }));
    await screen.findByText(BATCH_OUTCOME_UNKNOWN_MESSAGE);
    expect(storedSubmission()).toMatchObject({
      hadUnknownOutcome: true,
      requests: EDITED_REQUESTS,
    });

    await user.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(storedSubmission()).toBeNull();

    view.unmount();
    renderSection();
    await openSubmitDialog(user);
    expect(
      screen.queryByText(BATCH_OUTCOME_UNKNOWN_MESSAGE),
    ).not.toBeInTheDocument();
    expect(JSON.parse(screen.getByRole("textbox").value)).toEqual(
      SAMPLE_REQUESTS,
    );
    await user.click(screen.getByRole("button", { name: "Submit" }));

    await waitFor(() => expect(post).toHaveBeenCalledTimes(3));
    const [first, retry, next] = sentKeys();
    expect(retry).toBe(first);
    expect(next).toBeTruthy();
    expect(next).not.toBe(first);
  });

  it("clears the stored submission on Discard", async () => {
    post.mockResolvedValueOnce(OUTCOME_UNKNOWN).mockResolvedValueOnce(ACCEPTED);
    const user = userEvent.setup();
    const view = renderSection();
    await openSubmitDialog(user);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: EDITED } });
    await user.click(screen.getByRole("button", { name: "Submit" }));
    await screen.findByText(BATCH_OUTCOME_UNKNOWN_MESSAGE);
    expect(storedSubmission()).not.toBeNull();

    await user.click(discardButton());
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );
    expect(storedSubmission()).toBeNull();

    view.unmount();
    renderSection();
    await openSubmitDialog(user);
    expect(
      screen.queryByText(BATCH_OUTCOME_UNKNOWN_MESSAGE),
    ).not.toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: "Submit" }));

    await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
    const [first, second] = sentKeys();
    expect(second).toBeTruthy();
    expect(second).not.toBe(first);
  });

  it("keeps the key in memory when session storage throws", async () => {
    const denied = refuseSessionStorage();
    try {
      post
        .mockResolvedValueOnce(OUTCOME_UNKNOWN)
        .mockResolvedValueOnce(ACCEPTED);
      const user = userEvent.setup();
      renderSection();
      await openSubmitDialog(user);
      fireEvent.change(screen.getByRole("textbox"), {
        target: { value: EDITED },
      });
      await user.click(screen.getByRole("button", { name: "Submit" }));
      await screen.findByText(BATCH_OUTCOME_UNKNOWN_MESSAGE);

      await closeWithEscape();
      await openSubmitDialog(user);
      expect(screen.getByRole("textbox")).toHaveValue(EDITED);
      await user.click(screen.getByRole("button", { name: "Retry" }));

      await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
      const [first, retry] = sentKeys();
      expect(first).toBeTruthy();
      expect(retry).toBe(first);
      await waitFor(() =>
        expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
      );
      expectStorageRefused(denied);
    } finally {
      vi.unstubAllGlobals();
    }
    // Nothing reached the real storage.
    expect(sessionStorage.length).toBe(0);
  });

  it("shows another gateway's own submission and never sends one gateway's key to another", async () => {
    post
      .mockResolvedValueOnce(OUTCOME_UNKNOWN)
      .mockResolvedValueOnce(ACCEPTED)
      .mockResolvedValueOnce(ACCEPTED);
    const user = userEvent.setup();
    const view = renderSection();
    await openSubmitDialog(user);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: EDITED } });
    await user.click(screen.getByRole("button", { name: "Submit" }));
    await screen.findByText(BATCH_OUTCOME_UNKNOWN_MESSAGE);
    await closeWithEscape();
    const keyOne = sentKeys()[0];

    // The page moves to another gateway: a fresh form, no Retry, a new key.
    currentGateway.id = "gateway-2";
    view.rerenderSection();
    await openSubmitDialog(user);
    expect(
      screen.queryByText(BATCH_OUTCOME_UNKNOWN_MESSAGE),
    ).not.toBeInTheDocument();
    expect(JSON.parse(screen.getByRole("textbox").value)).toEqual(
      SAMPLE_REQUESTS,
    );
    await user.click(screen.getByRole("button", { name: "Submit" }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
    expect(sentUrls()[1]).toBe("/agentcc/gateways/gateway-2/submit-batch/");
    expect(sentKeys()[1]).toBeTruthy();
    expect(sentKeys()[1]).not.toBe(keyOne);
    expect(post.mock.calls[1][1].requests).toEqual(SAMPLE_REQUESTS);
    // gateway-1's submission is left as it was.
    expect(storedSubmission("gateway-1")).toMatchObject({
      key: keyOne,
      requests: EDITED_REQUESTS,
    });
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );

    // Back on gateway-1: its Retry state, form and key.
    currentGateway.id = "gateway-1";
    view.rerenderSection();
    await openSubmitDialog(user);
    expect(screen.getByText(BATCH_OUTCOME_UNKNOWN_MESSAGE)).toBeInTheDocument();
    expect(JSON.parse(screen.getByRole("textbox").value)).toEqual(
      EDITED_REQUESTS,
    );
    await user.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(3));
    expect(sentUrls()[2]).toBe("/agentcc/gateways/gateway-1/submit-batch/");
    expect(sentKeys()[2]).toBe(keyOne);
  });

  it("restores the Retry state and the key after a gateway switch when session storage throws", async () => {
    const denied = refuseSessionStorage();
    try {
      post
        .mockResolvedValueOnce(OUTCOME_UNKNOWN)
        .mockResolvedValueOnce(ACCEPTED);
      const user = userEvent.setup();
      const view = renderSection();
      await openSubmitDialog(user);
      fireEvent.change(screen.getByRole("textbox"), {
        target: { value: EDITED },
      });
      await user.click(screen.getByRole("button", { name: "Submit" }));
      await screen.findByText(BATCH_OUTCOME_UNKNOWN_MESSAGE);
      await closeWithEscape();
      const keyOne = sentKeys()[0];

      // The page moves to gateway-2 (the tab remounts): a fresh form.
      currentGateway.id = "gateway-2";
      view.rerenderSection();
      await openSubmitDialog(user);
      expect(
        screen.queryByText(BATCH_OUTCOME_UNKNOWN_MESSAGE),
      ).not.toBeInTheDocument();
      expect(JSON.parse(screen.getByRole("textbox").value)).toEqual(
        SAMPLE_REQUESTS,
      );
      await closeWithEscape();

      // Back on gateway-1 (remounted again): its Retry state, form and key.
      currentGateway.id = "gateway-1";
      view.rerenderSection();
      await openSubmitDialog(user);
      expect(
        screen.getByText(BATCH_OUTCOME_UNKNOWN_MESSAGE),
      ).toBeInTheDocument();
      expect(JSON.parse(screen.getByRole("textbox").value)).toEqual(
        EDITED_REQUESTS,
      );
      await user.click(screen.getByRole("button", { name: "Retry" }));

      await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
      expect(keyOne).toBeTruthy();
      expect(sentKeys()).toEqual([keyOne, keyOne]);
      expect(sentUrls()[1]).toBe("/agentcc/gateways/gateway-1/submit-batch/");
      expect(post.mock.calls[1][1]).toEqual(post.mock.calls[0][1]);
      await waitFor(() =>
        expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
      );
      expectStorageRefused(denied);
    } finally {
      vi.unstubAllGlobals();
    }
    // Nothing reached the real storage.
    expect(sessionStorage.length).toBe(0);
  });

  // The gateway id is the same in every organization. The organization
  // switch (and a sign-out) also clears every stored submission; this test
  // leaves them in place, so it shows the keying on its own.
  it("shows a fresh form after an organization switch, and the same organization and user get their submission back", async () => {
    post
      .mockResolvedValueOnce(OUTCOME_UNKNOWN)
      .mockResolvedValueOnce(ACCEPTED)
      .mockResolvedValueOnce(ACCEPTED);
    const user = userEvent.setup();
    const view = renderSection();
    await openSubmitDialog(user);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: EDITED } });
    await user.click(screen.getByRole("button", { name: "Submit" }));
    await screen.findByText(BATCH_OUTCOME_UNKNOWN_MESSAGE);
    await closeWithEscape();
    const keyOne = sentKeys()[0];

    // Same tab, same gateway id, another organization: a fresh, editable
    // form, no Retry, and a new key; org-1's requests are not sent.
    owner.organizationId = "org-2";
    view.rerenderSection();
    await openSubmitDialog(user);
    expect(
      screen.queryByText(BATCH_OUTCOME_UNKNOWN_MESSAGE),
    ).not.toBeInTheDocument();
    expect(screen.getByRole("textbox")).not.toHaveAttribute("readonly");
    expect(JSON.parse(screen.getByRole("textbox").value)).toEqual(
      SAMPLE_REQUESTS,
    );
    await user.click(screen.getByRole("button", { name: "Submit" }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(2));
    expect(sentKeys()[1]).toBeTruthy();
    expect(sentKeys()[1]).not.toBe(keyOne);
    expect(post.mock.calls[1][1].requests).toEqual(SAMPLE_REQUESTS);
    await waitFor(() =>
      expect(screen.queryByRole("dialog")).not.toBeInTheDocument(),
    );

    // Back in org-1 as the same user: its Retry state, form and key.
    owner.organizationId = ORG;
    view.rerenderSection();
    await openSubmitDialog(user);
    expect(screen.getByText(BATCH_OUTCOME_UNKNOWN_MESSAGE)).toBeInTheDocument();
    expect(JSON.parse(screen.getByRole("textbox").value)).toEqual(
      EDITED_REQUESTS,
    );
    await user.click(screen.getByRole("button", { name: "Retry" }));
    await waitFor(() => expect(post).toHaveBeenCalledTimes(3));
    expect(sentKeys()[2]).toBe(keyOne);
  });

  it("shows a fresh form to another account signed in on the same tab", async () => {
    post.mockResolvedValueOnce(OUTCOME_UNKNOWN);
    const user = userEvent.setup();
    const view = renderSection();
    await openSubmitDialog(user);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: EDITED } });
    await user.click(screen.getByRole("button", { name: "Submit" }));
    await screen.findByText(BATCH_OUTCOME_UNKNOWN_MESSAGE);
    await closeWithEscape();

    view.unmount();
    // As after a reload: only sessionStorage holds the submission.
    forgetBatchSubmissionsInMemory();
    owner.userId = "user-2";
    renderSection();
    await openSubmitDialog(user);

    expect(
      screen.queryByText(BATCH_OUTCOME_UNKNOWN_MESSAGE),
    ).not.toBeInTheDocument();
    expect(JSON.parse(screen.getByRole("textbox").value)).toEqual(
      SAMPLE_REQUESTS,
    );
    expect(storedSubmission("gateway-1", ORG, USER)).toMatchObject({
      requests: EDITED_REQUESTS,
    });
  });

  it("resends a stored key from within the safe-retry window", async () => {
    saveBatchSubmission(scopeOf("gateway-1"), {
      key: "stored-key",
      createdAt: Date.now() - 10 * 60 * 1000,
      hadUnknownOutcome: true,
      requests: EDITED_REQUESTS,
      maxConcurrency: 3,
    });
    post.mockResolvedValueOnce(ACCEPTED);
    const user = userEvent.setup();
    renderSection();
    await openSubmitDialog(user);

    expect(screen.getByText(BATCH_OUTCOME_UNKNOWN_MESSAGE)).toBeInTheDocument();
    expect(screen.getByRole("textbox")).toHaveAttribute("readonly");
    await user.click(screen.getByRole("button", { name: "Retry" }));

    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    expect(sentKeys()).toEqual(["stored-key"]);
    expect(post.mock.calls[0][1]).toEqual({
      requests: EDITED_REQUESTS,
      max_concurrency: 3,
    });
  });

  it("past the safe-retry window, stops calling a retry safe and sends a new key only after a confirm", async () => {
    saveBatchSubmission(scopeOf("gateway-1"), {
      key: "stored-key",
      createdAt: Date.now() - 2 * 60 * 60 * 1000,
      hadUnknownOutcome: true,
      requests: EDITED_REQUESTS,
      maxConcurrency: 5,
    });
    post.mockResolvedValueOnce(ACCEPTED);
    const user = userEvent.setup();
    renderSection();
    await openSubmitDialog(user);

    expect(
      screen.getByText(BATCH_OUTCOME_UNKNOWN_EXPIRED_MESSAGE),
    ).toBeInTheDocument();
    expect(
      screen.queryByText(BATCH_OUTCOME_UNKNOWN_MESSAGE),
    ).not.toBeInTheDocument();

    // The first click only asks.
    await user.click(screen.getByRole("button", { name: "Retry" }));
    expect(screen.getByText(BATCH_NEW_KEY_CONFIRM_MESSAGE)).toBeInTheDocument();
    expect(post).not.toHaveBeenCalled();

    await user.click(
      screen.getByRole("button", { name: "Submit as a new batch" }),
    );
    await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
    const [sent] = sentKeys();
    expect(sent).toBeTruthy();
    expect(sent).not.toBe("stored-key");
    expect(post.mock.calls[0][1]).toEqual({
      requests: EDITED_REQUESTS,
      max_concurrency: 5,
    });
  });
});
