import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import ImprovePromptDrawer from "../ImprovePromptDrawer";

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

describe("ImprovePromptDrawer WebSocket URL resolution", () => {
  beforeEach(() => {
    mocks.runPromptOverSocket.mockReset();
    mocks.enqueueSnackbar.mockReset();
    if (!Element.prototype.scrollTo) {
      Element.prototype.scrollTo = vi.fn();
    }
  });

  it("awaits async usePromptStreamUrl getter before opening WebSocket", async () => {
    const resolvedWsUrl = "ws://localhost:8000/ws/prompt-stream/?ticket=xyz789";
    const asyncGetter = vi.fn().mockResolvedValue(resolvedWsUrl);
    mocks.promptStreamUrl = asyncGetter;
    mocks.runPromptOverSocket.mockImplementation(({ onMessage }) => {
      onMessage({
        type: "improve_prompt",
        status: "completed",
        prompt: "Improved prompt text",
      });
      return { close: vi.fn() };
    });

    renderWithQueryClient(
      <ImprovePromptDrawer
        open
        onClose={vi.fn()}
        existingPrompt="Answer the user politely."
        onApplyPrompt={vi.fn()}
        allColumns={[]}
      />,
    );

    const inputs = screen.getAllByRole("textbox");
    const textarea = inputs[inputs.length - 1];
    fireEvent.change(textarea, {
      target: { value: "Make it more structured with bullet points" },
    });
    fireEvent.submit(textarea.closest("form"));

    await waitFor(() => {
      expect(asyncGetter).toHaveBeenCalledTimes(1);
      expect(mocks.runPromptOverSocket).toHaveBeenCalledTimes(1);
    });

    const callArg = mocks.runPromptOverSocket.mock.calls[0][0];
    expect(typeof callArg.url).toBe("string");
    expect(callArg.url).toBe(resolvedWsUrl);
  });
});
