import { describe, it, expect, vi, beforeEach } from "vitest";
import PropTypes from "prop-types";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("src/utils/axios", () => ({
  default: { post: vi.fn() },
}));

const axios = (await import("src/utils/axios")).default;
const { useRetryBuild, useResumeBuild } = await import("../retryBuild");

const EXPECTED_KEYS = (envId) => [
  ["harness-job", envId],
  ["harness-environment", envId],
  ["simulate-environments", "list"],
  ["harness-env-versions", envId],
];

const makeWrapper = () => {
  const queryClient = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  const Wrapper = ({ children }) => (
    <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
  );
  Wrapper.propTypes = { children: PropTypes.node };
  return { queryClient, Wrapper };
};

beforeEach(() => {
  axios.post.mockReset();
});

describe("useRetryBuild", () => {
  it("POSTs build retry and invalidates build queries on success", async () => {
    axios.post.mockResolvedValue({ data: { queued: true } });
    const { queryClient, Wrapper } = makeWrapper();
    const spy = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useRetryBuild("env-1"), {
      wrapper: Wrapper,
    });

    result.current.mutate({ startOver: true });

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.post).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/build/retry/",
      { start_over: true },
    );
    EXPECTED_KEYS("env-1").forEach((queryKey) =>
      expect(spy).toHaveBeenCalledWith({ queryKey }),
    );
  });

  it("invalidates build queries in onSettled when retry returns 409 conflict", async () => {
    axios.post.mockRejectedValue({
      statusCode: 409,
      error: "build_retry_not_failed",
      message: "Only a stopped build can be tried again.",
    });
    const { queryClient, Wrapper } = makeWrapper();
    const spy = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useRetryBuild("env-409"), {
      wrapper: Wrapper,
    });

    result.current.mutate();

    await waitFor(() => expect(result.current.isError).toBe(true));
    EXPECTED_KEYS("env-409").forEach((queryKey) =>
      expect(spy).toHaveBeenCalledWith({ queryKey }),
    );
  });
});

describe("useResumeBuild", () => {
  it("POSTs resume payload and invalidates build queries on success", async () => {
    axios.post.mockResolvedValue({ data: { resume_from: "validation" } });
    const { queryClient, Wrapper } = makeWrapper();
    const spy = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useResumeBuild("env-2"), {
      wrapper: Wrapper,
    });

    const payload = { secret_values: { OPENAI_API_KEY: "sk-test" } };
    result.current.mutate(payload);

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.post).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-2/build/resume/",
      payload,
    );
    EXPECTED_KEYS("env-2").forEach((queryKey) =>
      expect(spy).toHaveBeenCalledWith({ queryKey }),
    );
  });

  it("invalidates build queries in onSettled when resume returns 409 conflict", async () => {
    axios.post.mockRejectedValue({
      statusCode: 409,
      error: "build_not_awaiting_input",
      message: "This build is no longer waiting for input.",
    });
    const { queryClient, Wrapper } = makeWrapper();
    const spy = vi.spyOn(queryClient, "invalidateQueries");
    const { result } = renderHook(() => useResumeBuild("env-resume-409"), {
      wrapper: Wrapper,
    });

    result.current.mutate({ secret_values: { OPENAI_API_KEY: "sk-test" } });

    await waitFor(() => expect(result.current.isError).toBe(true));
    EXPECTED_KEYS("env-resume-409").forEach((queryKey) =>
      expect(spy).toHaveBeenCalledWith({ queryKey }),
    );
  });
});
