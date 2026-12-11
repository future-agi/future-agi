import React from "react";
import { describe, it, expect, vi, beforeEach, afterEach } from "vitest";
import { act, render, fireEvent, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { ThemeProvider, createTheme } from "@mui/material/styles";
import { runPromptOverSocket } from "src/sections/workbench/createPrompt/common";
import GeneratePromptDrawer from "../GeneratePromptDrawer";
import ImprovePromptDrawer from "src/components/ImprovePromptDrawer/ImprovePromptDrawer";

const mockGetPromptStreamUrl = vi.fn();

vi.mock(
  "src/sections/workbench/createPrompt/hooks/usePromptStreamUrl",
  () => ({
    usePromptStreamUrl: () => mockGetPromptStreamUrl,
  }),
);

vi.mock("src/hooks/useBeforeUnload", () => ({
  useBeforeUnload: vi.fn(),
}));

vi.mock("src/hooks/use-drawer-stack", () => ({
  coveredDrawerSx: () => ({}),
  useDrawerCovered: () => false,
}));

vi.mock("src/utils/Mixpanel", () => ({
  Events: {
    samplePromptSelected: "samplePromptSelected",
    promptImprovePromptClicked: "promptImprovePromptClicked",
  },
  PropertyName: {
    promptId: "promptId",
  },
  trackEvent: vi.fn(),
}));

vi.mock("notistack", () => ({
  enqueueSnackbar: vi.fn(),
}));

vi.mock("react-router-dom", () => ({
  useParams: () => ({ id: "prompt-1" }),
}));

vi.mock("src/components/svg-color", () => ({
  default: () => <span data-testid="svg-icon" />,
}));

vi.mock("src/components/markdown", () => ({
  default: ({ children }) => <div>{children}</div>,
}));

vi.mock("src/components/ImprovePromptDrawer/FollowUpBubble", () => ({
  default: ({ message }) => <div>{message}</div>,
}));

const theme = createTheme();

function renderWithProviders(ui) {
  const queryClient = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <ThemeProvider theme={theme}>{ui}</ThemeProvider>
    </QueryClientProvider>,
  );
}

describe("Prompt generation / improvement WebSocket URL resolution", () => {
  const createdSockets = [];
  const OriginalWebSocket = globalThis.WebSocket;

  beforeEach(() => {
    createdSockets.length = 0;
    mockGetPromptStreamUrl.mockReset();

    class FakeWebSocket {
      constructor(url) {
        this.url = url;
        this.sent = [];
        this.closed = false;
        this.readyState = 1;
        createdSockets.push(this);
        queueMicrotask(() => {
          this.onopen?.();
        });
      }

      send(data) {
        this.sent.push(JSON.parse(data));
      }

      close() {
        this.closed = true;
      }
    }

    globalThis.WebSocket = FakeWebSocket;
    if (!Element.prototype.scrollTo) {
      Element.prototype.scrollTo = vi.fn();
    }
  });

  afterEach(() => {
    globalThis.WebSocket = OriginalWebSocket;
  });

  it("runPromptOverSocket rejects a function instead of stringifying it into new WebSocket(fn)", () => {
    expect(() =>
      runPromptOverSocket({
        url: async () => "ws://127.0.0.1:8000/ws/prompt-stream/?ticket=abc",
        payload: { type: "generate_prompt" },
      }),
    ).toThrow(TypeError);
    expect(createdSockets).toHaveLength(0);
  });

  it("GeneratePromptDrawer awaits usePromptStreamUrl and opens WebSocket with the resolved URL string", async () => {
    const resolvedUrl =
      "ws://127.0.0.1:8000/ws/prompt-stream/?ticket=test-gen-ticket";
    mockGetPromptStreamUrl.mockResolvedValue(resolvedUrl);

    const { getByText } = renderWithProviders(
      <GeneratePromptDrawer
        open
        onClose={vi.fn()}
        promptFor={0}
        onApplyPrompt={vi.fn()}
        allColumns={[]}
      />,
    );

    fireEvent.click(getByText("Write me an email"));
    await waitFor(() => {
      expect(getByText("Generate").closest("button").disabled).toBe(false);
    });
    fireEvent.click(getByText("Generate"));

    await waitFor(() => {
      expect(mockGetPromptStreamUrl).toHaveBeenCalledTimes(1);
      expect(createdSockets).toHaveLength(1);
    });

    expect(createdSockets[0].url).toBe(resolvedUrl);
    expect(typeof createdSockets[0].url).toBe("string");

    await waitFor(() => {
      expect(createdSockets[0].sent).toHaveLength(1);
    });
    expect(createdSockets[0].sent[0]).toEqual({
      statement: "Write me an email",
      type: "generate_prompt",
    });

    act(() => {
      createdSockets[0].onmessage?.({
        data: JSON.stringify({
          type: "generate_prompt",
          status: "completed",
          current_activity: "generate_initial_prompt",
          prompt: "You are an email assistant.",
        }),
      });
    });

    await waitFor(() => {
      expect(getByText("You are an email assistant.")).toBeTruthy();
    });
  });

  it("ImprovePromptDrawer awaits usePromptStreamUrl and opens WebSocket with the resolved URL string", async () => {
    const resolvedUrl =
      "ws://127.0.0.1:8000/ws/prompt-stream/?ticket=test-improve-ticket";
    mockGetPromptStreamUrl.mockResolvedValue(resolvedUrl);

    const { getByRole, getByPlaceholderText } = renderWithProviders(
      <ImprovePromptDrawer
        open
        onClose={vi.fn()}
        existingPrompt={[{ type: "text", text: "Summarize this text." }]}
        onApplyPrompt={vi.fn()}
        promptFor={0}
      />,
    );

    const input = getByPlaceholderText(/Describe your task/i);
    fireEvent.change(input, { target: { value: "Make it concise" } });
    const submitButton = getByRole("button", { name: /^Improve$/i });
    await waitFor(() => {
      expect(submitButton.disabled).toBe(false);
    });
    fireEvent.click(submitButton);

    await waitFor(() => {
      expect(mockGetPromptStreamUrl).toHaveBeenCalledTimes(1);
      expect(createdSockets).toHaveLength(1);
    });

    expect(createdSockets[0].url).toBe(resolvedUrl);
    await waitFor(() => {
      expect(createdSockets[0].sent).toHaveLength(1);
    });
    expect(createdSockets[0].sent[0]).toEqual({
      existing_prompt: "Summarize this text.",
      improvement_requirements: "Make it concise",
      type: "improve_prompt",
    });
  });
});
