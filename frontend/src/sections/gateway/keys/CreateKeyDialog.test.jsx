import React, { useLayoutEffect, useState } from "react";
import PropTypes from "prop-types";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  QueryClient,
  QueryClientProvider,
  useQuery,
} from "@tanstack/react-query";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import CreateKeyDialog from "./CreateKeyDialog";

const { post } = vi.hoisted(() => ({ post: vi.fn() }));

vi.mock("src/utils/axios", () => ({
  default: { post },
  endpoints: { gateway: { createApiKey: "/test/create-key" } },
}));

const ISSUED = "synthetic-one-time-key-value";
const LIST_KEY = ["agentcc-api-keys", "gateway-a"];
let client;

function Harness({ gatewayId = "gateway-a" }) {
  const [open, setOpen] = useState(true);
  return (
    <QueryClientProvider client={client}>
      <button type="button" onClick={() => setOpen(true)}>
        Open key dialog
      </button>
      <CreateKeyDialog
        open={open}
        onClose={() => setOpen(false)}
        gatewayId={gatewayId}
      />
    </QueryClientProvider>
  );
}

Harness.propTypes = { gatewayId: PropTypes.string };

// Records the page HTML at each commit, after the DOM is updated and before
// any passive effect (such as the dialog's reset) runs.
function CommitObserver({ onCommit }) {
  useLayoutEffect(() => {
    onCommit(document.body.innerHTML);
  });
  return null;
}

CommitObserver.propTypes = { onCommit: PropTypes.func.isRequired };

// The key list beside the dialog: fetched once, then fresh for 30 s unless
// something invalidates it.
function KeyList({ rows }) {
  const { data } = useQuery({
    queryKey: LIST_KEY,
    queryFn: async () => [...rows],
    staleTime: 30000,
  });
  return (
    <ul aria-label="Keys">
      {(data ?? []).map((row) => (
        <li key={row}>{row}</li>
      ))}
    </ul>
  );
}

KeyList.propTypes = { rows: PropTypes.arrayOf(PropTypes.string).isRequired };

// The dialog with its props driven by the test, as the key page drives them.
function Page({
  open = true,
  gatewayId = "gateway-a",
  showDialog = true,
  rows,
  onCommit = () => {},
}) {
  return (
    <QueryClientProvider client={client}>
      {showDialog && (
        <CreateKeyDialog
          open={open}
          onClose={() => {}}
          gatewayId={gatewayId}
        />
      )}
      {rows && <KeyList rows={rows} />}
      <CommitObserver onCommit={onCommit} />
    </QueryClientProvider>
  );
}

Page.propTypes = {
  open: PropTypes.bool,
  gatewayId: PropTypes.string,
  showDialog: PropTypes.bool,
  rows: PropTypes.arrayOf(PropTypes.string),
  onCommit: PropTypes.func,
};

function renderPage(props) {
  const view = render(<Page {...props} />);
  return {
    ...view,
    rerender: (changes = {}) => view.rerender(<Page {...props} {...changes} />),
  };
}

function deferred() {
  let resolve;
  let reject;
  const promise = new Promise((done, fail) => {
    resolve = done;
    reject = fail;
  });
  return { promise, resolve, reject };
}

function stubClipboard(writeText) {
  Object.defineProperty(navigator, "clipboard", {
    configurable: true,
    value: { writeText },
  });
}

function restoreScope() {
  localStorage.setItem("fai_auth_generation", "generation-a");
  sessionStorage.setItem("organizationId", "organization-a");
  sessionStorage.setItem("workspaceId", "workspace-a");
}

const STORED_SCOPE = {
  organization: ["session", "organizationId"],
  workspace: ["session", "workspaceId"],
  "sign-in generation": ["local", "fai_auth_generation"],
};

// Applies one change to a page from renderPage: a stored scope value is
// changed first and then the page renders again.
function applyChange(change, rerender) {
  if (change === "cancel") {
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  } else if (change === "close") {
    rerender({ open: false });
  } else if (change === "gateway") {
    rerender({ gatewayId: "gateway-b" });
  } else if (change === "unmount") {
    rerender({ showDialog: false });
  } else {
    const [area, field] = STORED_SCOPE[change];
    const storage = area === "local" ? localStorage : sessionStorage;
    storage.setItem(field, "another-scope");
    rerender({});
  }
}

async function submit() {
  fireEvent.change(screen.getByLabelText(/Name/), {
    target: { value: "key one" },
  });
  fireEvent.click(screen.getByRole("button", { name: "Create" }));
  await waitFor(() => expect(post).toHaveBeenCalledTimes(1));
}

async function reopen() {
  fireEvent.click(
    await screen.findByRole("button", { name: "Open key dialog" }),
  );
}

const mutationStates = () =>
  JSON.stringify(
    client
      .getMutationCache()
      .getAll()
      .map((mutation) => mutation.state),
  );

beforeEach(() => {
  client = new QueryClient({ defaultOptions: { mutations: { retry: false } } });
  post.mockReset();
  restoreScope();
});

afterEach(() => {
  client.clear();
  localStorage.clear();
  sessionStorage.clear();
});

describe("CreateKeyDialog one-time key", () => {
  it("shows the issued key once and keeps it out of the mutation cache", async () => {
    post.mockResolvedValueOnce({
      data: { result: { id: "key-1", key: ISSUED } },
    });
    render(<Harness />);
    await submit();

    expect(await screen.findByDisplayValue(ISSUED)).toBeInTheDocument();
    expect(post.mock.calls[0][1]).toMatchObject({
      gateway_id: "gateway-a",
      name: "key one",
    });
    expect(mutationStates()).not.toContain(ISSUED);

    fireEvent.click(screen.getByRole("button", { name: "Done" }));
    await reopen();

    expect(screen.queryByDisplayValue(ISSUED)).toBeNull();
  });

  it.each([
    ["organization", "session", "organizationId"],
    ["workspace", "session", "workspaceId"],
    ["sign-in generation", "local", "fai_auth_generation"],
  ])(
    "discards a response that arrives after the %s changes",
    async (_label, area, field) => {
      client.setQueryData(LIST_KEY, []);
      const pending = deferred();
      post.mockReturnValueOnce(pending.promise);
      render(<Harness />);
      await submit();

      const storage = area === "local" ? localStorage : sessionStorage;
      storage.setItem(field, "another-scope");
      await act(async () =>
        pending.resolve({ data: { result: { key: ISSUED } } }),
      );

      expect(screen.queryByDisplayValue(ISSUED)).toBeNull();
      expect(mutationStates()).not.toContain(ISSUED);
      // The server stored the key, so the key list is refreshed anyway.
      expect(client.getQueryState(LIST_KEY).isInvalidated).toBe(true);
      expect(post).toHaveBeenCalledTimes(1);
    },
  );

  it("shows nothing when the gateway changes during a create", async () => {
    const pending = deferred();
    post.mockReturnValueOnce(pending.promise);
    const { rerender } = render(<Harness />);
    await submit();

    rerender(<Harness gatewayId="gateway-b" />);

    await act(async () =>
      pending.resolve({ data: { result: { key: ISSUED } } }),
    );
    expect(screen.queryByDisplayValue(ISSUED)).toBeNull();
    expect(screen.queryByText("API Key Created")).toBeNull();
    expect(post).toHaveBeenCalledTimes(1);
  });

  it("does not show a response that lands after the dialog was closed", async () => {
    const pending = deferred();
    post.mockReturnValueOnce(pending.promise);
    render(<Harness />);
    await submit();

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    await act(async () =>
      pending.resolve({ data: { result: { id: "key-1", key: ISSUED } } }),
    );
    await reopen();

    expect(screen.queryByDisplayValue(ISSUED)).toBeNull();
    expect(screen.getByRole("button", { name: "Create" })).toBeInTheDocument();
    expect(post).toHaveBeenCalledTimes(1);
  });

  it("keeps nothing from a create that settles after unmount", async () => {
    client.setQueryData(LIST_KEY, []);
    const pending = deferred();
    post.mockReturnValueOnce(pending.promise);
    const { unmount } = render(<Harness />);
    await submit();

    unmount();

    await act(async () =>
      pending.resolve({ data: { result: { key: ISSUED } } }),
    );
    expect(client.getMutationCache().getAll()).toHaveLength(0);
    expect(client.getQueryState(LIST_KEY).isInvalidated).toBe(true);
  });

  it("forgets the issued key and closes when another tab signs in", async () => {
    post.mockResolvedValueOnce({ data: { result: { key: ISSUED } } });
    render(<Harness />);
    await submit();
    expect(await screen.findByDisplayValue(ISSUED)).toBeInTheDocument();

    act(() => {
      localStorage.setItem("fai_auth_generation", "generation-b");
      window.dispatchEvent(
        new StorageEvent("storage", { key: "fai_auth_generation" }),
      );
    });

    expect(screen.queryByDisplayValue(ISSUED)).toBeNull();
    await reopen();
    expect(screen.queryByDisplayValue(ISSUED)).toBeNull();
  });

  it("copies the issued key without creating another", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    stubClipboard(writeText);
    post.mockResolvedValueOnce({ data: { result: { key: ISSUED } } });
    render(<Harness />);
    await submit();
    expect(await screen.findByDisplayValue(ISSUED)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Copy API key" }));

    await waitFor(() => expect(writeText).toHaveBeenCalledWith(ISSUED));
    expect(post).toHaveBeenCalledTimes(1);
  });

  it("does not copy the issued key after the workspace changes", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    stubClipboard(writeText);
    post.mockResolvedValueOnce({ data: { result: { key: ISSUED } } });
    render(<Harness />);
    await submit();
    expect(await screen.findByDisplayValue(ISSUED)).toBeInTheDocument();

    sessionStorage.setItem("workspaceId", "workspace-b");
    fireEvent.click(screen.getByRole("button", { name: "Copy API key" }));

    expect(writeText).not.toHaveBeenCalled();
    await reopen();
    expect(screen.queryByDisplayValue(ISSUED)).toBeNull();
  });

  it("shows a fixed message instead of the error text on a refused create", async () => {
    post.mockRejectedValueOnce({
      message: ISSUED,
      result: ISSUED,
      statusCode: 403,
    });
    render(<Harness />);
    await submit();

    expect(
      await screen.findByText("You do not have permission to create this key."),
    ).toBeInTheDocument();
    expect(screen.queryByText(ISSUED)).toBeNull();
    expect(client.getMutationCache().getAll()).toHaveLength(0);
  });

  it("asks the user to check the key list after a failed create", async () => {
    post.mockRejectedValueOnce({ message: "upstream detail", statusCode: 502 });
    render(<Harness />);
    await submit();

    expect(
      await screen.findByText(
        "Unable to create the key. Check the key list before trying again.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText("upstream detail")).toBeNull();
  });

  it("shows a fixed message when the clipboard refuses the copy", async () => {
    stubClipboard(vi.fn().mockRejectedValue({ message: ISSUED }));
    post.mockResolvedValueOnce({ data: { result: { key: ISSUED } } });
    render(<Harness />);
    await submit();
    expect(await screen.findByDisplayValue(ISSUED)).toBeInTheDocument();

    fireEvent.click(screen.getByRole("button", { name: "Copy API key" }));

    expect(
      await screen.findByText(
        "Unable to copy. Allow clipboard access and try again.",
      ),
    ).toBeInTheDocument();
    expect(screen.queryByText(ISSUED)).toBeNull();
  });
});

describe("CreateKeyDialog with a key on screen", () => {
  it.each([
    "gateway",
    "organization",
    "workspace",
    "sign-in generation",
    "close",
  ])(
    "never commits the key after the %s change, even before effects run",
    async (change) => {
      post.mockResolvedValueOnce({ data: { result: { key: ISSUED } } });
      const commits = [];
      const { rerender } = renderPage({
        onCommit: (html) => commits.push(html),
      });
      await submit();
      expect(await screen.findByDisplayValue(ISSUED)).toBeInTheDocument();

      commits.length = 0;
      applyChange(change, rerender);

      expect(commits.length).toBeGreaterThan(0);
      for (const html of commits) {
        expect(html).not.toContain(ISSUED);
        expect(html).not.toContain("API Key Created");
      }
      expect(screen.queryByDisplayValue(ISSUED)).toBeNull();

      // Going back to the original scope does not bring the key back.
      restoreScope();
      rerender({});
      expect(screen.queryByDisplayValue(ISSUED)).toBeNull();
      expect(screen.queryByText("API Key Created")).toBeNull();
      expect(post).toHaveBeenCalledTimes(1);
    },
  );
});

// The dialog stops waiting at Cancel, close, a scope change or unmount, but
// the server still finishes the create and stores the key. The key list must
// show that key once the server is done, with no second create and without
// showing the key in the dialog.
describe("key list after an abandoned create", () => {
  function abortAwareServer() {
    const rows = [];
    const done = deferred();
    post.mockImplementation((_url, body, config) => {
      // Server side: stores the key only once it has finished the create.
      const completed = done.promise.then(() => {
        rows.push(body.name);
        return { data: { result: { key: ISSUED } } };
      });
      // Client side: axios rejects as soon as a signal it was given aborts.
      return new Promise((resolve, reject) => {
        completed.then(resolve, reject);
        const signal = config?.signal;
        const cancel = () =>
          reject(
            Object.assign(new Error("canceled"), { code: "ERR_CANCELED" }),
          );
        if (signal?.aborted) cancel();
        signal?.addEventListener("abort", cancel);
      });
    });
    return { rows, complete: () => done.resolve() };
  }

  const keyList = () =>
    screen.getByRole("list", { name: "Keys", hidden: true });

  it.each([
    "cancel",
    "close",
    "gateway",
    "organization",
    "workspace",
    "sign-in generation",
    "unmount",
  ])(
    "lists the key once the server finishes a create left by %s",
    async (change) => {
      const server = abortAwareServer();
      const { rerender } = renderPage({ rows: server.rows });
      await waitFor(() =>
        expect(client.getQueryState(LIST_KEY)?.status).toBe("success"),
      );
      await submit();

      applyChange(change, rerender);
      // Let the dialog settle and any refresh it starts finish first.
      await act(async () => {
        await new Promise((done) => setTimeout(done, 20));
      });
      expect(keyList()).not.toHaveTextContent("key one");

      await act(async () => {
        server.complete();
      });

      await waitFor(() => expect(keyList()).toHaveTextContent("key one"));
      expect(post).toHaveBeenCalledTimes(1);
      expect(screen.queryByDisplayValue(ISSUED)).toBeNull();
      expect(screen.queryByText("API Key Created")).toBeNull();
    },
  );
});
