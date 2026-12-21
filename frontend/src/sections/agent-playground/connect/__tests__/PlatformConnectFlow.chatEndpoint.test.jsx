import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";

const postMock = vi.fn();
vi.mock("src/utils/axios", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    default: {
      ...actual.default,
      post: (...args) => postMock(...args),
      get: vi.fn().mockResolvedValue({ data: { result: [] } }),
    },
  };
});

vi.mock("src/auth/hooks", async (importOriginal) => ({
  ...(await importOriginal()),
  useAuthContext: () => ({ role: "Owner" }),
}));

import PlatformConnectFlow from "../PlatformConnectFlow";

const theme = createTheme();

describe("PlatformConnectFlow chat_endpoint (OME-1981)", () => {
  beforeEach(() => {
    postMock.mockReset();
    postMock.mockResolvedValue({
      data: {
        result: {
          agent_id: "agent-chat-1",
          agent_name: "My Self-Hosted Chat Agent",
          agent_type: "text",
          provider: "others",
        },
      },
    });
  });

  it("allows connecting an unauthenticated HTTP/OpenAI chat endpoint without requiring an API key", async () => {
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    const onConnected = vi.fn();

    render(
      <ThemeProvider theme={theme}>
        <QueryClientProvider client={qc}>
          <MemoryRouter>
            <PlatformConnectFlow
              platform="chat_endpoint"
              modality="text"
              onConnected={onConnected}
            />
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>,
    );

    fireEvent.change(screen.getByLabelText("Agent name"), {
      target: { value: "My Self-Hosted Chat Agent" },
    });
    fireEvent.change(screen.getByLabelText("Endpoint URL"), {
      target: { value: "http://host.docker.internal:8080/v1/chat/completions" },
    });
    fireEvent.change(screen.getByLabelText("Model name (optional)"), {
      target: { value: "qwen2.5-7b" },
    });
    fireEvent.change(screen.getByLabelText("System prompt"), {
      target: { value: "Helpful self-hosted billing assistant." },
    });

    const submit = screen.getByRole("button", { name: /connect agent/i });
    expect(submit).not.toBeDisabled();
    fireEvent.click(submit);

    await waitFor(() => expect(postMock).toHaveBeenCalledTimes(1));
    const [, body] = postMock.mock.calls[0];
    expect(body).toMatchObject({
      agent_name: "My Self-Hosted Chat Agent",
      provider: "others",
      websocket_url: "http://host.docker.internal:8080/v1/chat/completions",
      model: "qwen2.5-7b",
      description: "Helpful self-hosted billing assistant.",
    });
    expect(body.api_key).toBeUndefined();
    expect(body.authentication_method).toBeUndefined();
  });

  it("rejects non-http(s) endpoint URLs", () => {
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <ThemeProvider theme={theme}>
        <QueryClientProvider client={qc}>
          <MemoryRouter>
            <PlatformConnectFlow platform="chat_endpoint" modality="text" />
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>,
    );

    fireEvent.change(screen.getByLabelText("Endpoint URL"), {
      target: { value: "ftp://example.com/chat" },
    });
    expect(
      screen.getByText("Use an http:// or https:// endpoint URL"),
    ).toBeInTheDocument();
  });
});
