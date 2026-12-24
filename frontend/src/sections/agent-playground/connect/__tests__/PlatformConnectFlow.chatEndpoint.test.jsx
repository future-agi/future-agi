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

  const renderFlow = () => {
    const qc = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    });
    render(
      <ThemeProvider theme={theme}>
        <QueryClientProvider client={qc}>
          <MemoryRouter>
            <PlatformConnectFlow
              platform="chat_endpoint"
              modality="text"
              onConnected={vi.fn()}
            />
          </MemoryRouter>
        </QueryClientProvider>
      </ThemeProvider>,
    );
  };
  const type = (label, value) =>
    fireEvent.change(screen.getByLabelText(label), { target: { value } });
  const fillBasics = (url) => {
    type("Agent name", "Socket agent");
    type("Endpoint URL", url);
    type("System prompt", "Answers billing questions.");
  };

  it("saves a WebSocket agent with its own frame mapping", async () => {
    renderFlow();
    fireEvent.click(screen.getByRole("tab", { name: "WebSocket" }));
    fillBasics("wss://agent.example.com/chat");
    type(
      "Request message (optional)",
      '{"type": "user", "text": "{{new_message_content}}"}',
    );
    type("Reply text path", "data.text");
    type("End path (optional)", "data.type");
    type("End value", "done");
    type("Session id path (optional)", "data.session");

    fireEvent.click(screen.getByRole("button", { name: /connect agent/i }));

    await waitFor(() => expect(postMock).toHaveBeenCalledTimes(1));
    const [, body] = postMock.mock.calls[0];
    expect(body.websocket_url).toBe("wss://agent.example.com/chat");
    expect(body.chat_transport).toEqual({
      transport: "websocket",
      request_template: { type: "user", text: "{{new_message_content}}" },
      frames: {
        completion: { path: "data.type", values: ["done"] },
        text: [{ mode: "delta", path: "data.text" }],
      },
      session_path: "data.session",
    });
    expect(body.check_connection).toBeUndefined();
  });

  it("saves a WebSocket agent in the platform format with no mapping", async () => {
    renderFlow();
    fireEvent.click(screen.getByRole("tab", { name: "WebSocket" }));
    fillBasics("ws://agent.example.com/chat");
    fireEvent.click(screen.getByRole("button", { name: /connect agent/i }));
    await waitFor(() => expect(postMock).toHaveBeenCalledTimes(1));
    expect(postMock.mock.calls[0][1].chat_transport).toEqual({
      transport: "websocket",
    });
  });

  it("asks for a ws:// URL on the WebSocket transport and an http one on HTTP", () => {
    renderFlow();
    type("Endpoint URL", "wss://agent.example.com/chat");
    expect(
      screen.getByText("Use an http:// or https:// endpoint URL"),
    ).toBeInTheDocument();
    fireEvent.click(screen.getByRole("tab", { name: "WebSocket" }));
    type("Endpoint URL", "https://agent.example.com/chat");
    expect(
      screen.getByText("Use a ws:// or wss:// endpoint URL"),
    ).toBeInTheDocument();
  });

  it("saves an SSE agent with its request body and stream rules", async () => {
    renderFlow();
    fireEvent.click(screen.getByRole("tab", { name: "SSE" }));
    fillBasics("https://agent.example.com/stream");
    const submit = screen.getByRole("button", { name: /connect agent/i });
    expect(submit).toBeDisabled();
    type(
      "Request body",
      '{"text": "{{new_message_content}}", "id": "{{thread_id}}"}',
    );
    type("Reply text path", "data.delta");
    type("End path", "data.type");
    type("End value", "done");
    expect(submit).not.toBeDisabled();
    fireEvent.click(submit);

    await waitFor(() => expect(postMock).toHaveBeenCalledTimes(1));
    expect(postMock.mock.calls[0][1].chat_transport).toEqual({
      transport: "sse",
      request_template: {
        text: "{{new_message_content}}",
        id: "{{thread_id}}",
      },
      sse: {
        completion: { path: "data.type", values: ["done"] },
        text: [{ mode: "delta", path: "data.delta" }],
      },
    });
  });

  it("points a process agent to its uploaded code instead of saving it", () => {
    renderFlow();
    type("Agent name", "CLI agent");
    fireEvent.click(screen.getByRole("tab", { name: "Process" }));
    expect(
      screen.getByText(/runs from its uploaded code in our sandbox/),
    ).toBeInTheDocument();
    expect(screen.queryByLabelText("Endpoint URL")).not.toBeInTheDocument();
    expect(
      screen.getByRole("button", { name: /connect agent/i }),
    ).toBeDisabled();
    expect(
      screen.getAllByText("Process agents connect by uploading their code")
        .length,
    ).toBeGreaterThan(0);
  });

  it("checks the connection and shows continuity and capabilities", async () => {
    postMock.mockResolvedValueOnce({
      data: {
        message: "Connection checked",
        connection_check: {
          passed: true,
          method: "recalled_fact",
          transport: "websocket",
          turns: [{ success: true }, { success: true }],
          capabilities: {
            start: "ok",
            one_turn: "ok",
            multi_turn: "ok",
            streaming: "ok",
            cancel: "not_supported",
          },
        },
      },
    });
    renderFlow();
    fireEvent.click(screen.getByRole("tab", { name: "WebSocket" }));
    type("Endpoint URL", "wss://agent.example.com/chat");
    const checkButton = screen.getByRole("button", {
      name: /check connection/i,
    });
    // The check posts the create request, which needs the agent's name.
    expect(checkButton).toBeDisabled();
    type("Agent name", "Socket agent");
    expect(checkButton).not.toBeDisabled();

    fireEvent.click(checkButton);

    await waitFor(() => expect(postMock).toHaveBeenCalledTimes(1));
    const [, body] = postMock.mock.calls[0];
    expect(body.check_connection).toBe(true);
    expect(body.agent_name).toBe("Socket agent");
    expect(body.chat_transport).toEqual({ transport: "websocket" });
    expect(await screen.findByText("Same conversation")).toBeInTheDocument();
    expect(screen.getByText(/remembered what turn 1 said/)).toBeInTheDocument();
    expect(screen.getByText("Multi-turn")).toBeInTheDocument();
    expect(screen.getByText("Not supported")).toBeInTheDocument();
    expect(screen.getAllByText("Works")).toHaveLength(4);
  });

  it("shows why the connection check did not pass", async () => {
    postMock.mockResolvedValueOnce({
      data: {
        connection_check: {
          passed: false,
          method: null,
          transport: "http",
          turns: [
            { success: true },
            {
              success: false,
              error: "the agent did not finish its reply in time",
            },
          ],
          capabilities: {
            start: "ok",
            one_turn: "ok",
            multi_turn: "failed",
            streaming: "not_supported",
            cancel: "not_supported",
          },
        },
      },
    });
    renderFlow();
    type("Agent name", "HTTP agent");
    type("Endpoint URL", "https://agent.example.com/v1/chat/completions");
    fireEvent.click(screen.getByRole("button", { name: /check connection/i }));
    expect(await screen.findByText("Not kept")).toBeInTheDocument();
    expect(
      screen.getByText(/did not finish its reply in time/),
    ).toBeInTheDocument();
  });
});
