import React from "react";
import PropTypes from "prop-types";
import { act, fireEvent, renderHook, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, describe, expect, it, vi } from "vitest";

import { createSandboxesApi, sandboxRoutes } from "../api/sandboxesApi";
import { SandboxesApiProvider } from "../api/SandboxesApiContext";
import { sandboxKeys, useFileWatch } from "../api/queries";
import FilesTab from "../detail/FilesTab";
import { fakeApi, renderSandboxes, sandboxView } from "./helpers";
import { workspace } from "./session-mock";

vi.mock("src/contexts/WorkspaceContext", () => ({
  useWorkspace: () => workspace,
}));

const ID = "sbx_0123456789abcdef01234567";

afterEach(() => {
  vi.useRealTimers();
  vi.restoreAllMocks();
});

function createControlledWatch() {
  const calls = [];
  const watchFiles = vi.fn((id, options = {}) => {
    const close = vi.fn();
    let resolveDone;
    const done = new Promise((resolve) => {
      resolveDone = resolve;
    });
    const entry = {
      id,
      options,
      close,
      done,
      emitOpen: () => options.onOpen?.({ attempt: 1, mode: "stream" }),
      emitEvent: (ev) => options.onEvent?.(ev),
      finish: (result) => resolveDone(result),
    };
    calls.push(entry);
    return { close, done };
  });
  return { watchFiles, calls };
}

function makeWrapper(api, queryClient) {
  function Wrapper({ children }) {
    return (
      <QueryClientProvider client={queryClient}>
        <SandboxesApiProvider api={api}>{children}</SandboxesApiProvider>
      </QueryClientProvider>
    );
  }
  Wrapper.propTypes = { children: PropTypes.node };
  return Wrapper;
}

describe("sandbox file-watch client (sandboxesApi.watchFiles)", () => {
  it("opens GET /workspace/sandboxes/:id/files/watch with path/recursive query params and normalizes SSE frames", () => {
    const close = vi.fn();
    let captured;
    const openOmegaStream = vi.fn((path, options) => {
      captured = { path, options };
      return { close, done: Promise.resolve({ ended: true }) };
    });
    const api = createSandboxesApi({
      omegaJson: vi.fn(),
      openOmegaStream,
    });

    const received = [];
    const controller = new AbortController();
    const handle = api.watchFiles(ID, {
      path: "src/app",
      recursive: false,
      signal: controller.signal,
      onEvent: (ev) => received.push(ev),
    });

    expect(sandboxRoutes.filesWatch(ID)).toBe(
      `/workspace/sandboxes/${ID}/files/watch`,
    );
    expect(openOmegaStream).toHaveBeenCalledTimes(1);
    expect(captured.path).toBe(`/workspace/sandboxes/${ID}/files/watch`);
    expect(captured.options.method).toBe("GET");
    expect(captured.options.query).toEqual({
      path: "src/app",
      recursive: "false",
    });
    expect(captured.options.resumable).toBe(false);
    expect(captured.options.signal).toBe(controller.signal);

    captured.options.onEvent({
      event: "heartbeat",
      id: null,
      json: { sandboxId: ID, path: "src/app", status: "watching" },
    });
    captured.options.onEvent({
      event: "change",
      id: "4",
      json: {
        seq: 4,
        type: "create",
        path: "src/app/index.js",
        isDir: false,
        size: 42,
      },
    });
    captured.options.onEvent({
      event: "closed",
      id: null,
      json: { sandboxId: ID, reason: "hibernate" },
    });

    expect(received).toEqual([
      {
        event: "heartbeat",
        id: null,
        data: { sandboxId: ID, path: "src/app", status: "watching" },
        sandboxId: ID,
        path: "src/app",
        status: "watching",
      },
      {
        event: "change",
        id: "4",
        data: {
          seq: 4,
          type: "create",
          path: "src/app/index.js",
          isDir: false,
          size: 42,
        },
        seq: 4,
        type: "create",
        path: "src/app/index.js",
        isDir: false,
        size: 42,
      },
      {
        event: "closed",
        id: null,
        data: { sandboxId: ID, reason: "hibernate" },
        sandboxId: ID,
        reason: "hibernate",
      },
    ]);

    handle.close();
    expect(close).toHaveBeenCalledTimes(1);
  });
});

describe("useFileWatch hook", () => {
  it("subscribes live, immediately invalidates file queries on change events, and cleans up on unmount/disable", async () => {
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const ctrl = createControlledWatch();
    const api = fakeApi({ watchFiles: ctrl.watchFiles });
    const onEvent = vi.fn();

    const { result, rerender, unmount } = renderHook(
      ({ enabled, path }) => useFileWatch(ID, path, { enabled, onEvent }),
      {
        initialProps: { enabled: true, path: "src" },
        wrapper: makeWrapper(api, queryClient),
      },
    );

    expect(ctrl.watchFiles).toHaveBeenCalledTimes(1);
    expect(ctrl.calls[0].id).toBe(ID);
    expect(ctrl.calls[0].options.path).toBe("src");

    act(() => {
      ctrl.calls[0].emitOpen();
    });
    expect(result.current.mode).toBe("live");
    expect(result.current.connected).toBe(true);

    act(() => {
      ctrl.calls[0].emitEvent({
        event: "change",
        type: "modify",
        path: "src/app.js",
        isDir: false,
        size: 120,
        seq: 2,
      });
    });

    expect(onEvent).toHaveBeenCalledWith(
      expect.objectContaining({
        type: "modify",
        path: "src/app.js",
        seq: 2,
      }),
    );
    expect(result.current.lastEvent).toMatchObject({
      type: "modify",
      path: "src/app.js",
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: sandboxKeys.sub("ws-a", ID, "files"),
    });

    // Disabling (e.g., sandbox stops/hibernates) aborts and closes the stream
    rerender({ enabled: false, path: "src" });
    expect(ctrl.calls[0].close).toHaveBeenCalledTimes(1);
    expect(ctrl.calls[0].options.signal.aborted).toBe(true);
    expect(result.current.mode).toBe("idle");
    expect(result.current.connected).toBe(false);

    // Re-enabling starts a fresh stream; unmount cleans it up
    rerender({ enabled: true, path: "src" });
    expect(ctrl.watchFiles).toHaveBeenCalledTimes(2);
    unmount();
    expect(ctrl.calls[1].close).toHaveBeenCalledTimes(1);
    expect(ctrl.calls[1].options.signal.aborted).toBe(true);
  });

  it("falls back cleanly to 5s polling when watch is unsupported/unavailable and clears timers on unmount", async () => {
    vi.useFakeTimers();
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const ctrl = createControlledWatch();
    const api = fakeApi({ watchFiles: ctrl.watchFiles });

    const { result, unmount } = renderHook(
      () => useFileWatch(ID, "", { enabled: true }),
      { wrapper: makeWrapper(api, queryClient) },
    );

    expect(ctrl.watchFiles).toHaveBeenCalledTimes(1);

    await act(async () => {
      ctrl.calls[0].finish({ ok: false, status: 404, code: "not_found" });
      await Promise.resolve();
    });

    expect(result.current.mode).toBe("polling");
    expect(result.current.connected).toBe(false);

    invalidateSpy.mockClear();
    await act(async () => {
      vi.advanceTimersByTime(5_000);
    });
    expect(invalidateSpy).toHaveBeenCalledTimes(1);
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: sandboxKeys.sub("ws-a", ID, "files", ""),
    });

    // Unmount clears the fallback interval (0 leaked timers)
    unmount();
    invalidateSpy.mockClear();
    await act(async () => {
      vi.advanceTimersByTime(15_000);
    });
    expect(invalidateSpy).not.toHaveBeenCalled();
  });

  it("does not fall back to polling after server emits closed (sandbox hibernated/destroyed)", async () => {
    vi.useFakeTimers();
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const ctrl = createControlledWatch();
    const api = fakeApi({ watchFiles: ctrl.watchFiles });

    const { result } = renderHook(
      () => useFileWatch(ID, "", { enabled: true }),
      { wrapper: makeWrapper(api, queryClient) },
    );

    await act(async () => {
      ctrl.calls[0].emitEvent({ event: "closed", reason: "hibernate" });
      ctrl.calls[0].finish({ ended: true });
      await Promise.resolve();
    });

    expect(result.current.mode).toBe("idle");
    invalidateSpy.mockClear();
    await act(async () => {
      vi.advanceTimersByTime(15_000);
    });
    expect(invalidateSpy).not.toHaveBeenCalled();
  });

  it("reconnects with bounded backoff when server closes with reason expired and resumes live updates", async () => {
    vi.useFakeTimers();
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const ctrl = createControlledWatch();
    const api = fakeApi({ watchFiles: ctrl.watchFiles });
    const onEvent = vi.fn();

    const { result, unmount } = renderHook(
      () => useFileWatch(ID, "src", { enabled: true, onEvent }),
      { wrapper: makeWrapper(api, queryClient) },
    );

    expect(ctrl.watchFiles).toHaveBeenCalledTimes(1);
    act(() => {
      ctrl.calls[0].emitOpen();
    });
    expect(result.current.mode).toBe("live");
    expect(result.current.connected).toBe(true);

    // 15-minute server TTL close: reason="expired" must reconnect, not permanently idle
    await act(async () => {
      ctrl.calls[0].emitEvent({ event: "closed", reason: "expired" });
      ctrl.calls[0].finish({ ended: true });
      await Promise.resolve();
    });
    expect(ctrl.calls[0].close).toHaveBeenCalledTimes(1);
    expect(result.current.mode).toBe("reconnecting");
    expect(result.current.connected).toBe(false);
    expect(ctrl.watchFiles).toHaveBeenCalledTimes(1);

    // First reconnect fires after 500ms backoff
    await act(async () => {
      vi.advanceTimersByTime(500);
    });
    expect(ctrl.watchFiles).toHaveBeenCalledTimes(2);

    invalidateSpy.mockClear();
    act(() => {
      ctrl.calls[1].emitOpen();
    });
    expect(result.current.mode).toBe("live");
    expect(result.current.connected).toBe(true);
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: sandboxKeys.sub("ws-a", ID, "files"),
    });

    // Live events continue arriving on the reconnected stream
    act(() => {
      ctrl.calls[1].emitEvent({
        event: "change",
        type: "create",
        path: "src/fresh.js",
        isDir: false,
        seq: 1,
      });
    });
    expect(onEvent).toHaveBeenCalledWith(
      expect.objectContaining({ type: "create", path: "src/fresh.js" }),
    );

    // Subsequent expiry gets a fresh backoff cycle and reconnects cleanly again
    await act(async () => {
      ctrl.calls[1].emitEvent({ event: "closed", data: { reason: "expired" } });
      ctrl.calls[1].finish({ ended: true });
      await Promise.resolve();
    });
    expect(result.current.mode).toBe("reconnecting");
    await act(async () => {
      vi.advanceTimersByTime(500);
    });
    expect(ctrl.watchFiles).toHaveBeenCalledTimes(3);

    unmount();
    expect(ctrl.calls[2].close).toHaveBeenCalledTimes(1);
  });

  it("falls back to polling if reconnect attempts after reason expired fail", async () => {
    vi.useFakeTimers();
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
    const ctrl = createControlledWatch();
    const api = fakeApi({ watchFiles: ctrl.watchFiles });

    const { result, unmount } = renderHook(
      () => useFileWatch(ID, "", { enabled: true }),
      { wrapper: makeWrapper(api, queryClient) },
    );

    act(() => {
      ctrl.calls[0].emitOpen();
    });
    await act(async () => {
      ctrl.calls[0].emitEvent({ event: "closed", reason: "expired" });
      ctrl.calls[0].finish({ ended: true });
      await Promise.resolve();
    });
    expect(result.current.mode).toBe("reconnecting");

    // Attempt 1 (500ms) fails
    await act(async () => {
      vi.advanceTimersByTime(500);
      ctrl.calls[1].finish({ ok: false, status: 503 });
      await Promise.resolve();
    });
    expect(ctrl.watchFiles).toHaveBeenCalledTimes(2);
    expect(result.current.mode).toBe("reconnecting");

    // Attempt 2 (1500ms) fails
    await act(async () => {
      vi.advanceTimersByTime(1_500);
      ctrl.calls[2].finish({ ok: false, status: 503 });
      await Promise.resolve();
    });
    expect(ctrl.watchFiles).toHaveBeenCalledTimes(3);
    expect(result.current.mode).toBe("reconnecting");

    // Attempt 3 (3000ms) fails -> bounded backoff exhausted -> polling fallback
    await act(async () => {
      vi.advanceTimersByTime(3_000);
      ctrl.calls[3].finish({ ok: false, status: 503 });
      await Promise.resolve();
    });
    expect(ctrl.watchFiles).toHaveBeenCalledTimes(4);
    expect(result.current.mode).toBe("polling");
    expect(result.current.connected).toBe(false);

    invalidateSpy.mockClear();
    await act(async () => {
      vi.advanceTimersByTime(5_000);
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: sandboxKeys.sub("ws-a", ID, "files", ""),
    });
    unmount();
  });

  it.each(["paused", "destroyed", "stopped"])(
    "terminates cleanly to idle without reconnecting or polling on closed reason=%s",
    async (reason) => {
      vi.useFakeTimers();
      const queryClient = new QueryClient({
        defaultOptions: { queries: { retry: false } },
      });
      const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");
      const ctrl = createControlledWatch();
      const api = fakeApi({ watchFiles: ctrl.watchFiles });

      const { result } = renderHook(
        () => useFileWatch(ID, "", { enabled: true }),
        { wrapper: makeWrapper(api, queryClient) },
      );

      act(() => {
        ctrl.calls[0].emitOpen();
      });
      await act(async () => {
        ctrl.calls[0].emitEvent({ event: "closed", reason });
        ctrl.calls[0].finish({ ended: true });
        await Promise.resolve();
      });

      expect(result.current.mode).toBe("idle");
      expect(result.current.connected).toBe(false);
      invalidateSpy.mockClear();

      await act(async () => {
        vi.advanceTimersByTime(20_000);
      });
      expect(ctrl.watchFiles).toHaveBeenCalledTimes(1);
      expect(invalidateSpy).not.toHaveBeenCalled();
    },
  );
});

describe("FilesTab live file-watch integration", () => {
  it("subscribes to live file watch, refreshes immediately on change events, and cleans up on toggle/stop", async () => {
    const ctrl = createControlledWatch();
    let entries = [{ name: "notes.txt", size: 6, mode: "-rw-r--r--" }];
    const listFiles = vi.fn(async () => ({ path: "", entries }));
    const api = fakeApi({ listFiles, watchFiles: ctrl.watchFiles });

    const view = renderSandboxes(<FilesTab sandbox={sandboxView()} />, { api });

    await screen.findByText("notes.txt");
    await waitFor(() => expect(ctrl.watchFiles).toHaveBeenCalledTimes(1));

    // Emit a live file creation event -> immediate refresh + watch bar summary update
    entries = [
      { name: "notes.txt", size: 6, mode: "-rw-r--r--" },
      { name: "report.csv", size: 128, mode: "-rw-r--r--" },
    ];
    act(() => {
      ctrl.calls[0].emitOpen();
      ctrl.calls[0].emitEvent({
        event: "change",
        type: "create",
        path: "report.csv",
        isDir: false,
        size: 128,
        seq: 1,
      });
    });

    await screen.findByText("report.csv");
    expect(screen.getByTestId("files-watch-bar")).toHaveTextContent(
      "files.watch · Created report.csv",
    );

    // Toggling watch off closes the active stream
    fireEvent.click(screen.getByTestId("files-watch-toggle"));
    expect(ctrl.calls[0].close).toHaveBeenCalledTimes(1);
    expect(screen.getByTestId("files-watch-bar")).toHaveTextContent(
      "files.watch paused",
    );

    // Toggling back on re-subscribes; sandbox hibernating cleanly tears down the stream
    fireEvent.click(screen.getByTestId("files-watch-toggle"));
    await waitFor(() => expect(ctrl.watchFiles).toHaveBeenCalledTimes(2));

    view.rerender(<FilesTab sandbox={sandboxView({ state: "hibernated" })} />);
    expect(ctrl.calls[1].close).toHaveBeenCalledTimes(1);
  });

  it("falls back to 5s polling when watchFiles is unavailable in FilesTab", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const ctrl = createControlledWatch();
    const listFiles = vi.fn(async () => ({
      path: "",
      entries: [{ name: "a.txt", size: 1, mode: "-rw-r--r--" }],
    }));
    const api = fakeApi({ listFiles, watchFiles: ctrl.watchFiles });

    renderSandboxes(<FilesTab sandbox={sandboxView()} />, { api });

    await waitFor(() => expect(listFiles).toHaveBeenCalledTimes(1));
    await waitFor(() => expect(ctrl.watchFiles).toHaveBeenCalledTimes(1));

    await act(async () => {
      ctrl.calls[0].finish({ ok: false, status: 503, code: "unavailable" });
      await Promise.resolve();
    });

    expect(screen.getByTestId("files-watch-bar")).toHaveTextContent(
      "files.watch polling",
    );

    const callsBeforePoll = listFiles.mock.calls.length;
    await act(async () => {
      vi.advanceTimersByTime(5_100);
    });
    await waitFor(() =>
      expect(listFiles.mock.calls.length).toBeGreaterThan(callsBeforePoll),
    );
  });

  it("does not render live label when watch mode is idle after terminal server close", async () => {
    const ctrl = createControlledWatch();
    const listFiles = vi.fn(async () => ({
      path: "",
      entries: [{ name: "a.txt", size: 1, mode: "-rw-r--r--" }],
    }));
    const api = fakeApi({ listFiles, watchFiles: ctrl.watchFiles });

    renderSandboxes(<FilesTab sandbox={sandboxView()} />, { api });

    await screen.findByText("a.txt");
    await waitFor(() => expect(ctrl.watchFiles).toHaveBeenCalledTimes(1));

    // Before onOpen fires, mode is idle and must not show "files.watch live"
    expect(screen.getByTestId("files-watch-bar")).toHaveTextContent(
      "files.watch idle · 1 item",
    );
    expect(screen.getByTestId("files-watch-bar")).not.toHaveTextContent(
      "files.watch live",
    );

    // Once stream opens, label becomes live
    act(() => {
      ctrl.calls[0].emitOpen();
    });
    expect(screen.getByTestId("files-watch-bar")).toHaveTextContent(
      "files.watch live · 1 item",
    );

    // After terminal server close (stopped), label returns to non-live idle
    await act(async () => {
      ctrl.calls[0].emitEvent({ event: "closed", reason: "stopped" });
      ctrl.calls[0].finish({ ended: true });
      await Promise.resolve();
    });
    expect(screen.getByTestId("files-watch-bar")).toHaveTextContent(
      "files.watch idle · 1 item",
    );
    expect(screen.getByTestId("files-watch-bar")).not.toHaveTextContent(
      "files.watch live",
    );
  });

  it("reconnects transparently in FilesTab when stream closes with reason expired", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true });
    const ctrl = createControlledWatch();
    let entries = [{ name: "a.txt", size: 1, mode: "-rw-r--r--" }];
    const listFiles = vi.fn(async () => ({ path: "", entries }));
    const api = fakeApi({ listFiles, watchFiles: ctrl.watchFiles });

    renderSandboxes(<FilesTab sandbox={sandboxView()} />, { api });

    await screen.findByText("a.txt");
    await waitFor(() => expect(ctrl.watchFiles).toHaveBeenCalledTimes(1));

    act(() => {
      ctrl.calls[0].emitOpen();
    });
    expect(screen.getByTestId("files-watch-bar")).toHaveTextContent(
      "files.watch live · 1 item",
    );

    await act(async () => {
      ctrl.calls[0].emitEvent({ event: "closed", reason: "expired" });
      ctrl.calls[0].finish({ ended: true });
      await Promise.resolve();
    });
    expect(screen.getByTestId("files-watch-bar")).toHaveTextContent(
      "files.watch reconnecting · 1 item",
    );

    await act(async () => {
      vi.advanceTimersByTime(500);
    });
    await waitFor(() => expect(ctrl.watchFiles).toHaveBeenCalledTimes(2));

    entries = [
      ...entries,
      { name: "after-reconnect.txt", size: 8, mode: "-rw-r--r--" },
    ];
    act(() => {
      ctrl.calls[1].emitOpen();
      ctrl.calls[1].emitEvent({
        event: "change",
        type: "create",
        path: "after-reconnect.txt",
        isDir: false,
        seq: 1,
      });
    });

    await screen.findByText("after-reconnect.txt");
    expect(screen.getByTestId("files-watch-bar")).toHaveTextContent(
      "files.watch · Created after-reconnect.txt",
    );
  });
});
