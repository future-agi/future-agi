import { describe, it, expect, beforeEach, vi } from "vitest";
import { renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";

vi.mock("src/utils/axios", async (importOriginal) => ({
  ...(await importOriginal()),
  default: { post: vi.fn() },
}));

const axios = (await import("src/utils/axios")).default;
const {
  designReviewKey,
  useAddDesignEdit,
  useApproveDesign,
  useDiscardDesign,
} = await import("../designReview");
const { harnessEnvironmentKey } = await import("../environment");

const REVISION = "a".repeat(64);

const makeWrapper = () => {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false }, mutations: { retry: false } },
  });
  const wrapper = ({ children }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return { client, wrapper };
};

describe("useApproveDesign", () => {
  beforeEach(() => {
    axios.post.mockReset();
  });

  it("approves the revision on screen", async () => {
    axios.post.mockResolvedValue({ data: { status: "approved" } });
    const { wrapper } = makeWrapper();

    const { result } = renderHook(() => useApproveDesign("env-1"), { wrapper });
    result.current.mutate(REVISION);

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.post).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/design-review/approve/",
      { revision: REVISION },
    );
  });

  // A row waiting for approval is polled slowly, so approving must refresh
  // My Environments at once rather than wait for the next poll.
  it("refreshes My Environments as soon as the design is approved", async () => {
    axios.post.mockResolvedValue({ data: { status: "approved" } });
    const { client, wrapper } = makeWrapper();
    const spy = vi.spyOn(client, "invalidateQueries");

    const { result } = renderHook(() => useApproveDesign("env-1"), { wrapper });
    result.current.mutate(REVISION);

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(spy).toHaveBeenCalledWith({
      queryKey: ["simulate-environments", "list"],
    });
  });

  it("reads the design again when the server refuses a stale one", async () => {
    axios.post.mockRejectedValue({ statusCode: 409 });
    const { client, wrapper } = makeWrapper();
    const spy = vi.spyOn(client, "invalidateQueries");

    const { result } = renderHook(() => useApproveDesign("env-1"), { wrapper });
    result.current.mutate(REVISION);

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(spy).toHaveBeenCalledWith({ queryKey: designReviewKey("env-1") });
  });

  it("reads the job again on a refusal so a closed design leaves the review", async () => {
    axios.post.mockRejectedValue({
      statusCode: 409,
      error: "design_review_closed",
    });
    const { client, wrapper } = makeWrapper();
    const spy = vi.spyOn(client, "invalidateQueries");

    const { result } = renderHook(() => useApproveDesign("env-1"), { wrapper });
    result.current.mutate(REVISION);

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(spy).toHaveBeenCalledWith({ queryKey: ["harness-job", "env-1"] });
    expect(spy).toHaveBeenCalledWith({
      queryKey: harnessEnvironmentKey("env-1"),
    });
  });

  it("leaves the design alone on other refusals", async () => {
    axios.post.mockRejectedValue({ statusCode: 503 });
    const { client, wrapper } = makeWrapper();
    const spy = vi.spyOn(client, "invalidateQueries");

    const { result } = renderHook(() => useApproveDesign("env-1"), { wrapper });
    result.current.mutate(REVISION);

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(spy).not.toHaveBeenCalled();
  });
});

describe("useDiscardDesign", () => {
  beforeEach(() => {
    axios.post.mockReset();
  });

  it("discards through the design review and refreshes My Environments", async () => {
    axios.post.mockResolvedValue({ data: { status: "discarded" } });
    const { client, wrapper } = makeWrapper();
    const spy = vi.spyOn(client, "invalidateQueries");

    const { result } = renderHook(() => useDiscardDesign("env-1"), { wrapper });
    result.current.mutate();

    await waitFor(() => expect(result.current.isSuccess).toBe(true));
    expect(axios.post).toHaveBeenCalledWith(
      "/simulate/api/harness-environments/env-1/design-review/discard/",
      {},
    );
    expect(spy).toHaveBeenCalledWith({
      queryKey: ["simulate-environments", "list"],
    });
  });
});

describe.each([
  [
    "useAddDesignEdit",
    () => useAddDesignEdit,
    { op: "remove", kind: "tool", id: "t1" },
  ],
  ["useDiscardDesign", () => useDiscardDesign, undefined],
])("%s on a closed design", (_name, hook, variables) => {
  beforeEach(() => {
    axios.post.mockReset();
  });

  it("reads the design and the job again", async () => {
    axios.post.mockRejectedValue({
      statusCode: 409,
      error: "design_review_closed",
    });
    const { client, wrapper } = makeWrapper();
    const spy = vi.spyOn(client, "invalidateQueries");
    const useHook = hook();

    const { result } = renderHook(() => useHook("env-1"), { wrapper });
    result.current.mutate(variables);

    await waitFor(() => expect(result.current.isError).toBe(true));
    expect(spy).toHaveBeenCalledWith({ queryKey: designReviewKey("env-1") });
    expect(spy).toHaveBeenCalledWith({ queryKey: ["harness-job", "env-1"] });
  });
});
