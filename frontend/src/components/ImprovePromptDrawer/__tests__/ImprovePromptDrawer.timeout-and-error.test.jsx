import React from "react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import ImprovePromptDrawer, {
  IMPROVE_PROMPT_TIMEOUT_MS,
} from "../ImprovePromptDrawer";

const mocks = vi.hoisted(() => ({
  promptStreamUrl: "ws://localhost:8000/ws/prompt-stream/?ticket=test",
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

function renderDrawer(props) {
  const queryClient = new QueryClient({
    defaultOptions: {
      queries: { retry: false },
      mutations: { retry: false },
    },
  });
  return render(
    <QueryClientProvider client={queryClient}>
      <ImprovePromptDrawer
        open
        onClose={vi.fn()}
        existingPrompt="Answer the user politely."
        onApplyPrompt={vi.fn()}
        variables={[]}
        {...props}
      />
    </QueryClientProvider>,
  );
}

function getPromptTextarea() {
  const inputs = screen.getAllByRole("textbox");
  return inputs[inputs.length - 1];
}

function submitImprovement(text = "Make it concise and structured") {
  const textarea = getPromptTextarea();
  fireEvent.change(textarea, { target: { value: text } });
  fireEvent.submit(textarea.closest("form"));
}

describe("ImprovePromptDrawer timeout and error recovery", () => {
  beforeEach(() => {
    mocks.runPromptOverSocket.mockReset();
    mocks.enqueueSnackbar.mockReset();
    if (!Element.prototype.scrollTo) {
      Element.prototype.scrollTo = vi.fn();
    }
  });

  afterEach(() => {
    vi.useRealTimers();
  });

  it("times out cleanly, closes socket, shows error alert, and re-enables Improve button", async () => {
    vi.useFakeTimers();
    const closeSpy = vi.fn();
    mocks.runPromptOverSocket.mockReturnValue({ close: closeSpy });

    renderDrawer();
    submitImprovement();

    await act(async () => {
      await Promise.resolve();
    });
    expect(mocks.runPromptOverSocket).toHaveBeenCalledTimes(1);

    const improveBtn = screen.getByRole("button", { name: /^Improve$/i });
    expect(improveBtn).toBeDisabled();

    await act(async () => {
      vi.advanceTimersByTime(IMPROVE_PROMPT_TIMEOUT_MS);
    });

    expect(closeSpy).toHaveBeenCalled();
    expect(
      screen.getByText(/Prompt improvement timed out\. Please try again\./i),
    ).toBeInTheDocument();
    expect(getPromptTextarea()).not.toBeDisabled();
    fireEvent.change(getPromptTextarea(), { target: { value: "Retry prompt" } });
    await act(async () => {
      await Promise.resolve();
    });
    expect(improveBtn).not.toBeDisabled();
  });

  it("recovers with error alert when backend sends an empty final completion", async () => {
    const closeSpy = vi.fn();
    let capturedHandlers;
    mocks.runPromptOverSocket.mockImplementation((opts) => {
      capturedHandlers = opts;
      return { close: closeSpy };
    });

    renderDrawer();
    submitImprovement();

    await waitFor(() => {
      expect(mocks.runPromptOverSocket).toHaveBeenCalledTimes(1);
    });

    act(() => {
      capturedHandlers.onMessage({
        type: "improve_prompt",
        status: "completed",
        current_activity: "generate_refined_prompt",
        prompt: "",
      });
    });

    await waitFor(() => {
      expect(
        screen.getByText(
          /Prompt improvement returned an empty result\. Please try again\./i,
        ),
      ).toBeInTheDocument();
    });
    expect(getPromptTextarea()).not.toBeDisabled();
    fireEvent.change(getPromptTextarea(), { target: { value: "Retry prompt" } });
    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: /^Improve$/i }),
      ).not.toBeDisabled();
    });
  });

  it("recovers with inline error alert on backend error frame and socket onError", async () => {
    const closeSpy = vi.fn();
    let capturedHandlers;
    mocks.runPromptOverSocket.mockImplementation((opts) => {
      capturedHandlers = opts;
      return { close: closeSpy };
    });

    renderDrawer();
    submitImprovement();

    await waitFor(() => {
      expect(mocks.runPromptOverSocket).toHaveBeenCalledTimes(1);
    });

    act(() => {
      capturedHandlers.onMessage({
        type: "improve_prompt",
        status: "error",
        error: "Provider request timed out",
      });
    });

    await waitFor(() => {
      expect(screen.getByText("Provider request timed out")).toBeInTheDocument();
    });
    expect(closeSpy).toHaveBeenCalled();
    expect(getPromptTextarea()).not.toBeDisabled();
    fireEvent.change(getPromptTextarea(), { target: { value: "Retry prompt" } });
    await waitFor(() => {
      expect(
        screen.getByRole("button", { name: /^Improve$/i }),
      ).not.toBeDisabled();
    });
  });

  // The workbench names the message by its index and saves what it is given.
  it("offers no Apply after a failed run, only once there is a result", async () => {
    let capturedHandlers;
    mocks.runPromptOverSocket.mockImplementation((opts) => {
      capturedHandlers = opts;
      return { close: vi.fn() };
    });
    const onApplyPrompt = vi.fn();
    renderDrawer({ onApplyPrompt, promptFor: 0 });
    submitImprovement();
    await waitFor(() =>
      expect(mocks.runPromptOverSocket).toHaveBeenCalledTimes(1),
    );
    act(() =>
      capturedHandlers.onMessage({
        type: "improve_prompt",
        status: "error",
        error: "Provider rejected request",
      }),
    );
    expect(
      await screen.findByText("Provider rejected request"),
    ).toBeInTheDocument();
    const apply = screen.getByRole("button", { name: "Apply" });
    expect(apply).toBeDisabled();
    expect(screen.getByLabelText("Copy")).toBeDisabled();

    submitImprovement("Try again");
    await waitFor(() =>
      expect(mocks.runPromptOverSocket).toHaveBeenCalledTimes(2),
    );
    act(() =>
      capturedHandlers.onMessage({
        type: "improve_prompt",
        status: "completed",
        current_activity: "generate_refined_prompt",
        prompt: "Answer politely and briefly.",
      }),
    );
    await waitFor(() => expect(apply).toBeEnabled());
    fireEvent.click(apply);
    expect(onApplyPrompt).toHaveBeenCalledTimes(1);
    expect(onApplyPrompt).toHaveBeenCalledWith(
      0,
      "Answer politely and briefly.",
    );
  });

  it("closes on Apply, also when the result was closed after a failed run before", async () => {
    let capturedHandlers;
    mocks.runPromptOverSocket.mockImplementation((opts) => {
      capturedHandlers = opts;
      return { close: vi.fn() };
    });
    const onClose = vi.fn();
    renderDrawer({ onClose, promptFor: 0 });
    submitImprovement();
    await waitFor(() =>
      expect(mocks.runPromptOverSocket).toHaveBeenCalledTimes(1),
    );
    act(() =>
      capturedHandlers.onMessage({
        type: "improve_prompt",
        status: "error",
        error: "Provider rejected request",
      }),
    );
    await screen.findByText("Provider rejected request");
    // The result's own close button is the last button of the window.
    fireEvent.click(screen.getAllByRole("button").at(-1));
    await waitFor(() => expect(onClose).toHaveBeenCalledTimes(1));

    submitImprovement("Try again");
    await waitFor(() =>
      expect(mocks.runPromptOverSocket).toHaveBeenCalledTimes(2),
    );
    act(() =>
      capturedHandlers.onMessage({
        type: "improve_prompt",
        status: "completed",
        prompt: "Answer politely and briefly.",
      }),
    );
    const apply = screen.getByRole("button", { name: "Apply" });
    await waitFor(() => expect(apply).toBeEnabled());
    fireEvent.click(apply);
    expect(onClose).toHaveBeenCalledTimes(2);
  });

  it("does not show an error toast when the user closes the drawer mid-improvement", async () => {
    let capturedHandlers;
    const closeSpy = vi.fn(() => {
      capturedHandlers?.onClose?.({ code: 1000 });
    });
    mocks.runPromptOverSocket.mockImplementation((opts) => {
      capturedHandlers = opts;
      return { close: closeSpy };
    });

    renderDrawer();
    submitImprovement();

    await waitFor(() => {
      expect(mocks.runPromptOverSocket).toHaveBeenCalledTimes(1);
    });

    // Click drawer close IconButton (uses SvgColor span), then confirm closing mid-improvement.
    const closeIconBtn = screen
      .getAllByRole("button")
      .find((btn) => !btn.textContent?.trim());
    fireEvent.click(closeIconBtn);
    const confirmBtn = await screen.findByRole("button", { name: /^Confirm$/i });
    fireEvent.click(confirmBtn);

    expect(closeSpy).toHaveBeenCalled();
    expect(mocks.enqueueSnackbar).not.toHaveBeenCalled();
  });

  it("does not show an error toast when unmounting mid-improvement", async () => {
    let capturedHandlers;
    const closeSpy = vi.fn(() => {
      capturedHandlers?.onClose?.({ code: 1000 });
    });
    mocks.runPromptOverSocket.mockImplementation((opts) => {
      capturedHandlers = opts;
      return { close: closeSpy };
    });

    const { unmount } = renderDrawer();
    submitImprovement();

    await waitFor(() => {
      expect(mocks.runPromptOverSocket).toHaveBeenCalledTimes(1);
    });

    unmount();

    expect(closeSpy).toHaveBeenCalled();
    expect(mocks.enqueueSnackbar).not.toHaveBeenCalled();
  });
});
