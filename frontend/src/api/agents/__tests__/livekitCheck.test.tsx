import type { ReactNode } from "react";
import { act, renderHook, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import axios from "src/utils/axios";
import { useLivekitCheck, type LivekitCredentials } from "../livekitCheck";

const credentials: LivekitCredentials = {
  livekitUrl: "wss://livekit.example.test",
  livekitApiKey: "synthetic-key",
  livekitApiSecret: "synthetic-secret",
  livekitAgentName: "agent",
};

const renderCheck = () => {
  const client = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  const wrapper = ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  );
  return renderHook((props: LivekitCredentials) => useLivekitCheck(props), {
    wrapper,
    initialProps: credentials,
  });
};

describe("useLivekitCheck", () => {
  const post = vi.spyOn(axios, "post");

  beforeEach(() => {
    post.mockReset();
  });

  it("shows the server's reason for a refused check", async () => {
    post.mockRejectedValue({
      error: "The API key was rejected.",
      statusCode: 400,
    });
    const { result } = renderCheck();

    act(() => result.current.run());

    await waitFor(() => expect(result.current.status).toBe("invalid"));
    expect(result.current.error).toBe("The API key was rejected.");
  });

  it("falls back to its own text when the failure carries none", async () => {
    post.mockRejectedValue({ statusCode: 502 });
    const { result } = renderCheck();

    act(() => result.current.run());

    await waitFor(() => expect(result.current.status).toBe("invalid"));
    expect(result.current.error).toBe("Validation failed");
  });

  it("drops the answer once a credential changes", async () => {
    post.mockResolvedValue({ data: { result: { valid: true } } });
    const { result, rerender } = renderCheck();

    act(() => result.current.run());
    await waitFor(() => expect(result.current.status).toBe("valid"));

    rerender({ ...credentials, livekitApiSecret: "another-secret" });
    expect(result.current.status).toBe("idle");
    expect(result.current.error).toBe("");
  });
});
