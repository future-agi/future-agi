import React from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
} from "@testing-library/react";
import RerunDialog from "../RerunDialog";
import { insightsKeys } from "../insightsApi";

const mocks = vi.hoisted(() => ({
  post: vi.fn(),
  rememberPopulation: vi.fn(),
  recallPopulation: vi.fn(() => ["row-1", "row-2"]),
}));

vi.mock("src/sections/projects/ScopeFilterBar", () => ({
  default: () => null,
}));

vi.mock("src/utils/axios", () => ({
  default: { post: (...args) => mocks.post(...args) },
  readQuery: vi.fn(),
  endpoints: {
    project: {
      insightsRuns: () => "/tracer/insights/runs/",
    },
  },
}));

vi.mock("../insightsApi", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    usePopulationCount: () => ({
      data: { total: 42, credits: null, setup: null },
      isLoading: false,
      isPlaceholderData: false,
      isError: false,
    }),
    recallPopulation: (...args) => mocks.recallPopulation(...args),
    rememberPopulation: (...args) => mocks.rememberPopulation(...args),
  };
});

function createDeferred() {
  let resolve;
  let reject;
  const promise = new Promise((res, rej) => {
    resolve = res;
    reject = rej;
  });
  return { promise, resolve, reject };
}

const FIXED_CONFIG = {
  id: "cfg",
  name: "Weekly Errors",
  unit: "traces",
  sample_size: 50,
  scope: { preset: "fixed", label: "Selected traces" },
};

function renderDialog(overrides = {}) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const invalidateSpy = vi.spyOn(client, "invalidateQueries");
  const onClose = vi.fn();
  const onStarted = vi.fn();
  const view = render(
    <QueryClientProvider client={client}>
      <RerunDialog
        open
        projectId="proj-1"
        config={FIXED_CONFIG}
        onClose={onClose}
        onStarted={onStarted}
        {...overrides}
      />
    </QueryClientProvider>,
  );
  return { ...view, client, invalidateSpy, onClose, onStarted };
}

afterEach(() => {
  vi.clearAllMocks();
});

describe("RerunDialog", () => {
  it("aborts the request and skips follow-up actions when cancelled while starting", async () => {
    const deferred = createDeferred();
    mocks.post.mockReturnValueOnce(deferred.promise);
    const { invalidateSpy, onStarted } = renderDialog();

    fireEvent.click(screen.getByRole("button", { name: "Run again" }));
    await waitFor(() =>
      expect(
        screen.getByRole("button", { name: "Starting…" }),
      ).toBeInTheDocument(),
    );

    const [, , options] = mocks.post.mock.calls[0];
    expect(options?.signal).toBeDefined();
    expect(options.signal.aborted).toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    expect(options.signal.aborted).toBe(true);

    await act(async () => {
      deferred.resolve({
        data: { status: true, result: { config_id: "cfg", run_id: "run-1" } },
      });
      await Promise.resolve();
    });

    expect(onStarted).not.toHaveBeenCalled();
    expect(mocks.rememberPopulation).not.toHaveBeenCalled();
    expect(invalidateSpy).not.toHaveBeenCalled();
  });

  it("aborts the request and skips onStarted when unmounted while starting", async () => {
    const deferred = createDeferred();
    mocks.post.mockReturnValueOnce(deferred.promise);
    const { unmount, invalidateSpy, onStarted } = renderDialog();

    fireEvent.click(screen.getByRole("button", { name: "Run again" }));
    await waitFor(() => expect(mocks.post).toHaveBeenCalledTimes(1));

    const [, , options] = mocks.post.mock.calls[0];
    expect(options.signal.aborted).toBe(false);

    unmount();
    expect(options.signal.aborted).toBe(true);

    await act(async () => {
      deferred.resolve({
        data: { status: true, result: { config_id: "cfg", run_id: "run-2" } },
      });
      await Promise.resolve();
    });

    expect(onStarted).not.toHaveBeenCalled();
    expect(invalidateSpy).not.toHaveBeenCalled();
  });

  it("calls onStarted and invalidates queries when the start completes", async () => {
    mocks.post.mockResolvedValueOnce({
      data: { status: true, result: { config_id: "cfg", run_id: "run-3" } },
    });
    const { invalidateSpy, onStarted } = renderDialog();

    fireEvent.click(screen.getByRole("button", { name: "Run again" }));

    await waitFor(() => expect(onStarted).toHaveBeenCalledWith("cfg", "run-3"));
    expect(onStarted).toHaveBeenCalledTimes(1);
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: insightsKeys.config("cfg"),
    });
    expect(invalidateSpy).toHaveBeenCalledWith({
      queryKey: ["insights", "configs"],
    });
  });
});
