import React from "react";
import PropTypes from "prop-types";
import { act, cleanup, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

const h = vi.hoisted(() => ({
  get: vi.fn(),
  post: vi.fn(),
  notify: vi.fn(),
  tenant: "workspace-a",
}));
vi.mock("src/utils/axios", async (original) => ({
  ...(await original()),
  default: { get: h.get, post: h.post },
}));
vi.mock("src/contexts/WorkspaceContext", () => ({
  readSessionOrgId: () => "org-a",
  readSessionWorkspace: () => ({ id: h.tenant }),
}));
vi.mock("src/components/snackbar", () => ({
  enqueueSnackbar: h.notify,
  closeSnackbar: vi.fn(),
}));

import useIterateSession, { sessionDraft } from "../useIterateSession";
import { resetIterateStore, useIterateStore } from "../iterateStore";

const defaults = {
  scope: "all",
  rows: [],
  messages: null,
  model: null,
  trials: 1,
  carryOver: true,
  quickTest: false,
  tab: "model",
};
const result = (runId, draft = {}) => ({
  data: { result: { experiment_id: "experiment-a", run_id: runId, draft } },
});
const deferred = () => {
  let resolve;
  const promise = new Promise((r) => {
    resolve = r;
  });
  return { promise, resolve };
};
let client;
function Wrapper({ children }) {
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>;
}
Wrapper.propTypes = { children: PropTypes.node };
function mount(runId = "run-a") {
  useIterateStore.getState().open({ runId });
  return renderHook(
    ({ id }) => {
      const drafts = useIterateStore((s) => s.drafts);
      return useIterateSession({
        opened: true,
        canEdit: true,
        parent: {
          run_id: id,
          experiment_id: "experiment-a",
          config: { prompt: { messages: [] } },
        },
        draft: { ...defaults, ...drafts[id] },
      });
    },
    { wrapper: Wrapper, initialProps: { id: runId } },
  );
}
const patch = (value, runId = "run-a") =>
  act(() => useIterateStore.getState().patchDraft(runId, value));
beforeEach(() => {
  vi.clearAllMocks();
  resetIterateStore();
  h.tenant = "workspace-a";
  client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  h.get.mockImplementation(async (url) =>
    result(url.includes("run-b") ? "run-b" : "run-a"),
  );
  h.post.mockImplementation(async (_url, body) => result("run-a", body.draft));
});
afterEach(() => {
  cleanup();
  client.clear();
  resetIterateStore();
});

describe("persisted iteration drafts", () => {
  it("hydrates without writing defaults over the saved draft", async () => {
    const pending = deferred();
    h.get.mockReturnValue(pending.promise);
    const view = mount();
    expect(view.result.current).toBe(false);
    expect(h.post).not.toHaveBeenCalled();
    await act(async () =>
      pending.resolve(
        result("run-a", { messages: ["Saved"], model: { temperature: 0.2 } }),
      ),
    );
    await waitFor(() => expect(view.result.current).toBe(true));
    expect(useIterateStore.getState().drafts["run-a"].messages).toEqual([
      "Saved",
    ]);
    await new Promise((resolve) => setTimeout(resolve, 350));
    expect(h.post).not.toHaveBeenCalled();
  });

  it("ignores a late read after switching runs", async () => {
    const pending = deferred();
    h.get.mockImplementation((url) =>
      url.includes("run-a")
        ? pending.promise
        : Promise.resolve(result("run-b", { messages: ["Other"] })),
    );
    const view = mount();
    view.rerender({ id: "run-b" });
    await waitFor(() => expect(view.result.current).toBe(true));
    await act(async () =>
      pending.resolve(result("run-a", { messages: ["Late"] })),
    );
    expect(useIterateStore.getState().drafts["run-b"].messages).toEqual([
      "Other",
    ]);
    expect(useIterateStore.getState().drafts["run-a"]).toBeUndefined();
  });

  it("does not send a queued edit after the tenant changes", async () => {
    const view = mount();
    await waitFor(() => expect(view.result.current).toBe(true));
    patch({ model: { temperature: 0.2 } });
    h.tenant = "workspace-b";
    await new Promise((resolve) => setTimeout(resolve, 350));
    expect(h.post).not.toHaveBeenCalled();
    view.rerender({ id: "run-a" });
    await waitFor(() => expect(view.result.current).toBe(true));
    expect(useIterateStore.getState().drafts["run-a"].model).toBeUndefined();
  });

  it("serializes edits while an earlier write is pending", async () => {
    const pending = deferred();
    h.post.mockReturnValueOnce(pending.promise);
    const view = mount();
    await waitFor(() => expect(view.result.current).toBe(true));
    patch({ model: { temperature: 0.2 } });
    await waitFor(() => expect(h.post).toHaveBeenCalledTimes(1));
    patch({ model: { temperature: 0.4 } });
    await new Promise((resolve) => setTimeout(resolve, 350));
    expect(h.post).toHaveBeenCalledTimes(1);
    await act(async () =>
      pending.resolve(result("run-a", { model: { temperature: 0.2 } })),
    );
    await waitFor(() => expect(h.post).toHaveBeenCalledTimes(2));
    expect(h.post.mock.calls[1][1].draft.model.temperature).toBe(0.4);
    expect(useIterateStore.getState().drafts["run-a"].model.temperature).toBe(
      0.4,
    );
  });

  it("persists a reversion made while an earlier write is pending", async () => {
    const pending = deferred();
    h.post.mockReturnValueOnce(pending.promise);
    const view = mount();
    await waitFor(() => expect(view.result.current).toBe(true));
    patch({ trials: 2 });
    await waitFor(() => expect(h.post).toHaveBeenCalledTimes(1));
    patch({ trials: 1 });
    await new Promise((resolve) => setTimeout(resolve, 350));
    await act(async () => pending.resolve(result("run-a", { trials: 2 })));
    await waitFor(() => expect(h.post).toHaveBeenCalledTimes(2));
    expect(h.post.mock.calls[1][1].draft.trials).toBe(1);
  });

  it("saves local edits after remounting before the debounce finishes", async () => {
    const first = mount();
    await waitFor(() => expect(first.result.current).toBe(true));
    patch({ model: { temperature: 0.2 } });
    first.unmount();
    const second = mount();
    await waitFor(() => expect(second.result.current).toBe(true));
    await waitFor(() => expect(h.post).toHaveBeenCalledTimes(1));
    expect(h.post.mock.calls[0][1].draft.model.temperature).toBe(0.2);
  });

  it("leaves failed reads unsaved and reports the failure only once", async () => {
    h.get.mockRejectedValue(new Error("Unavailable"));
    const view = mount();
    await waitFor(() => expect(view.result.current).toBe(true));
    patch({ model: { temperature: 0.2 } });
    await new Promise((resolve) => setTimeout(resolve, 350));
    expect(h.post).not.toHaveBeenCalled();
    expect(h.notify).toHaveBeenCalledTimes(1);
  });

  it("drops queued writes when the store is reset", async () => {
    const view = mount();
    await waitFor(() => expect(view.result.current).toBe(true));
    patch({ model: { temperature: 0.2 } });
    act(() => resetIterateStore());
    await new Promise((resolve) => setTimeout(resolve, 350));
    expect(h.post).not.toHaveBeenCalled();
  });

  it("projects only the supported session fields", () => {
    expect(
      sessionDraft({
        ...defaults,
        causeId: "finding",
        ran: {},
        saveName: "v2",
        model: { id: "model-a", temperature: 0.2, tools: [] },
      }),
    ).toEqual({
      scope: "all",
      rows: [],
      trials: 1,
      carryOver: true,
      quickTest: false,
      tab: "model",
      model: { id: "model-a", temperature: 0.2 },
    });
  });
});
