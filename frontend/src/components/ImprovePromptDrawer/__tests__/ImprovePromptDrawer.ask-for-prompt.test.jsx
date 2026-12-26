import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import ImprovePromptDrawer from "../ImprovePromptDrawer";

const mocks = vi.hoisted(() => ({ runPromptOverSocket: vi.fn() }));

vi.mock("src/sections/workbench/createPrompt/hooks/usePromptStreamUrl", () => ({
  usePromptStreamUrl: () => "ws://localhost:8000/ws/prompt-stream/?ticket=test",
}));
vi.mock(
  "src/sections/workbench/createPrompt/common",
  async (importOriginal) => ({
    ...(await importOriginal()),
    runPromptOverSocket: (...args) => mocks.runPromptOverSocket(...args),
  }),
);

const EMPTY_MESSAGE = [{ type: "text", text: "" }];
const onApplyPrompt = vi.fn();

const renderDrawer = (props) =>
  render(
    <ImprovePromptDrawer
      open
      onClose={vi.fn()}
      existingPrompt={EMPTY_MESSAGE}
      onApplyPrompt={onApplyPrompt}
      variables={[]}
      promptFor={1}
      askForPrompt
      {...props}
    />,
  );

const promptField = () => screen.queryByLabelText(/Prompt to improve/);
const type = (element, value) =>
  fireEvent.change(element, { target: { value } });
const wishField = () =>
  screen.getByPlaceholderText("Say what should be better...");
const improve = () => screen.getByRole("button", { name: "Improve" });
const lastRun = () => mocks.runPromptOverSocket.mock.lastCall[0];

describe("ImprovePromptDrawer on a message without text", () => {
  beforeEach(() => {
    mocks.runPromptOverSocket.mockReset().mockReturnValue({ close: vi.fn() });
    onApplyPrompt.mockReset();
    Element.prototype.scrollTo ??= vi.fn();
  });

  it("asks for the prompt, and runs only when both fields have text", async () => {
    renderDrawer();

    expect(promptField()).toHaveValue("");
    type(wishField(), "Make it shorter");
    await waitFor(() => expect(wishField()).toHaveValue("Make it shorter"));
    expect(improve()).toBeDisabled();
    type(promptField(), "   ");
    expect(improve()).toBeDisabled();
    fireEvent.submit(wishField().closest("form"));
    await act(async () => {});
    expect(mocks.runPromptOverSocket).not.toHaveBeenCalled();

    type(promptField(), "Answer every question at length.");
    await waitFor(() => expect(improve()).toBeEnabled());
    fireEvent.click(improve());

    // What the server's handle_improve_prompt reads; it refuses an empty
    // existing_prompt.
    await waitFor(() =>
      expect(mocks.runPromptOverSocket).toHaveBeenCalledTimes(1),
    );
    expect(lastRun().payload).toEqual({
      existing_prompt: "Answer every question at length.",
      improvement_requirements: "Make it shorter",
      type: "improve_prompt",
    });
  });

  it("keeps the prompt after a failed run, then improves its own answer", async () => {
    renderDrawer();
    type(promptField(), "Answer at length.");
    type(wishField(), "Shorter");
    await waitFor(() => expect(improve()).toBeEnabled());
    fireEvent.click(improve());
    await waitFor(() =>
      expect(mocks.runPromptOverSocket).toHaveBeenCalledTimes(1),
    );
    act(() =>
      lastRun().onMessage({
        type: "improve_prompt",
        status: "error",
        error: "Provider request timed out",
      }),
    );
    expect(promptField()).toHaveValue("Answer at length.");

    type(wishField(), "Shorter, please");
    await waitFor(() => expect(improve()).toBeEnabled());
    fireEvent.click(improve());
    await waitFor(() =>
      expect(mocks.runPromptOverSocket).toHaveBeenCalledTimes(2),
    );
    expect(lastRun().payload.existing_prompt).toBe("Answer at length.");
    act(() =>
      lastRun().onMessage({
        type: "improve_prompt",
        status: "completed",
        current_activity: "generate_refined_prompt",
        prompt: "Answer briefly.",
      }),
    );

    // The answer is what gets better from now on.
    await waitFor(() => expect(promptField()).toBeNull());
    fireEvent.click(screen.getByRole("button", { name: "Apply" }));
    expect(onApplyPrompt).toHaveBeenCalledWith(1, "Answer briefly.");
  });

  it("does not ask when the message has text, nor in the other places that use the window", () => {
    const { unmount } = renderDrawer({
      existingPrompt: [{ type: "text", text: "Answer politely." }],
    });
    expect(promptField()).toBeNull();
    expect(
      screen.getByPlaceholderText("Describe your task..."),
    ).toBeInTheDocument();
    unmount();

    renderDrawer({ askForPrompt: undefined });
    expect(promptField()).toBeNull();
  });
});
