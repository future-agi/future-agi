import { describe, it, expect, beforeEach, vi } from "vitest";
import PropTypes from "prop-types";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return { ...actual, default: { post: vi.fn() } };
});

const axiosMod = await import("src/utils/axios");
const axios = axiosMod.default;
const { endpoints } = axiosMod;
const { useReRunExperiment, useStopExperiment } = await import("../api");

function makeWrapper() {
  const queryClient = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  function Wrapper({ children }) {
    return (
      <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
    );
  }
  Wrapper.propTypes = { children: PropTypes.node };
  return Wrapper;
}

describe("Experiment api mutations", () => {
  beforeEach(() => {
    axios.post.mockReset();
  });

  it("useReRunExperiment posts only experiment_ids without unknown select_all field", async () => {
    axios.post.mockResolvedValueOnce({ data: { status: true } });
    const onSuccess = vi.fn();

    const { result } = renderHook(
      () => useReRunExperiment(["exp-1"], false, onSuccess),
      { wrapper: makeWrapper() },
    );

    act(() => {
      result.current.reRunExperiment();
    });

    await waitFor(() => expect(onSuccess).toHaveBeenCalledTimes(1));
    expect(axios.post).toHaveBeenCalledTimes(1);
    const [url, payload] = axios.post.mock.calls[0];
    expect(url).toBe(endpoints.develop.experiment.rerun);
    expect(payload).toEqual({ experiment_ids: ["exp-1"] });
    expect(Object.prototype.hasOwnProperty.call(payload, "select_all")).toBe(
      false,
    );
  });

  it("useReRunExperiment omits select_all even when callers pass true", async () => {
    axios.post.mockResolvedValueOnce({ data: { status: true } });

    const { result } = renderHook(
      () => useReRunExperiment(["exp-1", "exp-2"], true),
      { wrapper: makeWrapper() },
    );

    act(() => {
      result.current.reRunExperiment();
    });

    await waitFor(() => expect(axios.post).toHaveBeenCalledTimes(1));
    const [, payload] = axios.post.mock.calls[0];
    expect(payload).toEqual({ experiment_ids: ["exp-1", "exp-2"] });
    expect("select_all" in payload).toBe(false);
  });

  it("useStopExperiment posts to the stop endpoint and invokes onSuccess", async () => {
    axios.post.mockResolvedValueOnce({ data: { status: true } });
    const onSuccess = vi.fn();

    const { result } = renderHook(() => useStopExperiment("exp-1", onSuccess), {
      wrapper: makeWrapper(),
    });

    act(() => {
      result.current.stopExperiment();
    });

    await waitFor(() => expect(onSuccess).toHaveBeenCalledTimes(1));
    // The stop body is ModelHubEmptyRequest: an empty object, not no body.
    expect(axios.post).toHaveBeenCalledWith(
      endpoints.develop.experiment.stop("exp-1"),
      {},
    );
  });
});
