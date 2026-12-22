import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import GeneratePromptDrawer from "../GeneratePromptDrawer";

const mocks = vi.hoisted(() => ({
  promptStreamUrl: null,
  runPromptOverSocket: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));

vi.mock(
  "src/sections/workbench/createPrompt/hooks/usePromptStreamUrl",
  () => ({
    usePromptStreamUrl: () => mocks.promptStreamUrl,
  }),
);

vi.mock(
  "src/sections/workbench/createPrompt/common",
  async (importOriginal) => {
    const actual = await importOriginal();
    return {
      ...actual,
      runPromptOverSocket: (...args) => mocks.runPromptOverSocket(...args),
    };
  },
);

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    enqueueSnackbar: (...args) => mocks.enqueueSnackbar(...args),
  };
});

function renderWithQueryClient(ui) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  return render(
    <QueryClientProvider client={queryClient}>{ui}</QueryClientProvider>,
  );
}

describe("GeneratePromptDrawer WebSocket URL resolution", () => {
  beforeEach(() => {
    mocks.runPromptOverSocket.mockReset();
    mocks.enqueueSnackbar.mockReset();
  });

  it("awaits async usePromptStreamUrl getter before opening WebSocket", async () => {
    const resolvedWsUrl = "ws://localhost:8000/ws/prompt-stream/?ticket=abc123";
    const asyncGetter = vi.fn().mockResolvedValue(resolvedWsUrl);
    mocks.promptStreamUrl = asyncGetter;
    mocks.runPromptOverSocket.mockImplementation(({ onMessage }) => {
      onMessage({
        type: "generate_prompt",
        status: "completed",
        prompt: "Generated system prompt",
      });
      return { close: vi.fn() };
    });

    renderWithQueryClient(
      <GeneratePromptDrawer
        open
        onClose={vi.fn()}
        promptFor={0}
        onApplyPrompt={vi.fn()}
        allColumns={[]}
      />,
    );

    const textarea = screen.getByRole("textbox");
    fireEvent.change(textarea, {
      target: { value: "Generate a concise customer support prompt" },
    });
    fireEvent.submit(textarea.closest("form"));

    await waitFor(() => {
      expect(asyncGetter).toHaveBeenCalledTimes(1);
      expect(mocks.runPromptOverSocket).toHaveBeenCalledTimes(1);
    });

    const callArg = mocks.runPromptOverSocket.mock.calls[0][0];
    expect(typeof callArg.url).toBe("string");
    expect(callArg.url).toBe(resolvedWsUrl);
    expect(callArg.url).not.toContain("=>");
  });

  it("passes synchronous string URL directly to runPromptOverSocket", async () => {
    const directWsUrl = "ws://localhost:8000/ws/prompt-stream/?token=tok";
    mocks.promptStreamUrl = directWsUrl;
    mocks.runPromptOverSocket.mockImplementation(({ onMessage }) => {
      onMessage({
        type: "generate_prompt",
        status: "completed",
        prompt: "Generated prompt",
      });
      return { close: vi.fn() };
    });

    renderWithQueryClient(
      <GeneratePromptDrawer
        open
        onClose={vi.fn()}
        promptFor={0}
        onApplyPrompt={vi.fn()}
        allColumns={[]}
      />,
    );

    const textarea = screen.getByRole("textbox");
    fireEvent.change(textarea, {
      target: { value: "Write a summarization prompt" },
    });
    fireEvent.submit(textarea.closest("form"));

    await waitFor(() => {
      expect(mocks.runPromptOverSocket).toHaveBeenCalledTimes(1);
    });

    expect(mocks.runPromptOverSocket.mock.calls[0][0].url).toBe(directWsUrl);
  });

  it("surfaces error and skips socket creation when URL resolves empty", async () => {
    mocks.promptStreamUrl = vi.fn().mockResolvedValue("");

    renderWithQueryClient(
      <GeneratePromptDrawer
        open
        onClose={vi.fn()}
        promptFor={0}
        onApplyPrompt={vi.fn()}
        allColumns={[]}
      />,
    );

    const textarea = screen.getByRole("textbox");
    fireEvent.change(textarea, {
      target: { value: "Write a triage prompt" },
    });
    fireEvent.submit(textarea.closest("form"));

    await waitFor(() => {
      expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
        "Failed to connect. Please try again.",
        { variant: "error" },
      );
    });

    expect(mocks.runPromptOverSocket).not.toHaveBeenCalled();
  });

  it("shows an error and keeps Apply unavailable when completion has no prompt text", async () => {
    mocks.promptStreamUrl = "ws://localhost:8000/ws/prompt-stream/?token=tok";
    const onApplyPrompt = vi.fn();
    mocks.runPromptOverSocket.mockImplementation(({ onMessage }) => {
      onMessage({
        type: "generate_prompt",
        status: "completed",
        prompt: "   ",
      });
      return { close: vi.fn() };
    });

    renderWithQueryClient(
      <GeneratePromptDrawer
        open
        onClose={vi.fn()}
        promptFor={0}
        onApplyPrompt={onApplyPrompt}
        allColumns={[]}
      />,
    );

    const textarea = screen.getByRole("textbox");
    fireEvent.change(textarea, {
      target: { value: "Write a triage prompt" },
    });
    fireEvent.submit(textarea.closest("form"));

    await waitFor(() => {
      expect(mocks.enqueueSnackbar).toHaveBeenCalledWith(
        "No prompt text was generated. Please try again.",
        { variant: "error" },
      );
    });

    expect(onApplyPrompt).not.toHaveBeenCalled();
    expect(screen.queryByText("Continue")).toBeNull();
  });
});
