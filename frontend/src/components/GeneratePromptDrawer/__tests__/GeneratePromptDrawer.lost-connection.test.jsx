import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import GeneratePromptDrawer from "../GeneratePromptDrawer";

const mocks = vi.hoisted(() => ({
  runPromptOverSocket: vi.fn(),
  enqueueSnackbar: vi.fn(),
}));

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
vi.mock("notistack", async (importOriginal) => ({
  ...(await importOriginal()),
  enqueueSnackbar: (...args) => mocks.enqueueSnackbar(...args),
}));

const DESCRIPTION = "A prompt that answers refund questions";
const onApplyPrompt = vi.fn();
const lastRun = () => mocks.runPromptOverSocket.mock.lastCall[0];
const said = () => mocks.enqueueSnackbar.mock.calls.map(([words]) => words);

const generate = async () => {
  const view = render(
    <GeneratePromptDrawer
      open
      onClose={vi.fn()}
      promptFor={1}
      onApplyPrompt={onApplyPrompt}
      allColumns={[]}
    />,
  );
  const field = screen.getByRole("textbox");
  fireEvent.change(field, { target: { value: DESCRIPTION } });
  fireEvent.submit(field.closest("form"));
  await waitFor(() =>
    expect(mocks.runPromptOverSocket).toHaveBeenCalledTimes(1),
  );
  // What the server sends while it writes (websocket_direct_manager.py).
  act(() =>
    lastRun().onMessage({
      type: "generate_prompt",
      generation_id: "g1",
      current_activity: "generate_initial_prompt",
      status: "running",
      chunk: "You are",
      chunk_pos: 1,
    }),
  );
  return view;
};

describe("GeneratePromptDrawer when no prompt comes back", () => {
  beforeEach(() => {
    mocks.enqueueSnackbar.mockReset();
    onApplyPrompt.mockReset();
    mocks.runPromptOverSocket.mockReset().mockImplementation((run) => ({
      // The browser reports every close, the page's own too.
      close: () => run.onClose({ code: 1005 }),
    }));
  });

  it("says that the connection was lost, and keeps the description", async () => {
    await generate();
    act(() => lastRun().onClose({ code: 1006 }));

    expect(said()).toEqual([
      "Connection closed before the prompt was generated. Please try again.",
    ]);
    expect(await screen.findByRole("textbox")).toHaveValue(DESCRIPTION);
    expect(screen.queryByRole("button", { name: "Continue" })).toBeNull();
    expect(onApplyPrompt).not.toHaveBeenCalled();
  });

  it("says a refusal once, also when the connection closes after it", async () => {
    await generate();
    act(() => {
      lastRun().onMessage({
        type: "generate_prompt",
        generation_id: "g1",
        status: "error",
        error: "Provider rejected request",
      });
      lastRun().onClose({ code: 1000 });
    });

    expect(said()).toEqual(["Provider rejected request"]);
    expect(await screen.findByRole("textbox")).toHaveValue(DESCRIPTION);
  });

  it("says nothing when the person leaves the page meanwhile", async () => {
    const { unmount } = await generate();
    unmount();
    expect(said()).toEqual([]);
  });

  it("says nothing when the person closes the window meanwhile", async () => {
    await generate();
    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.click(await screen.findByRole("button", { name: "Confirm" }));
    await act(async () => {});
    expect(said()).toEqual([]);
  });

  it.each([
    [
      "a refusal",
      ({ onMessage }) =>
        onMessage({ type: "error", status: "error", message: "No model key" }),
      "No model key",
    ],
    [
      "a refused sign-in",
      ({ onClose }) => onClose({ code: 4003, reason: "Permission denied" }),
      "Permission denied",
    ],
    [
      "a connection error",
      ({ onError }) => onError(new Event("error")),
      "Failed to connect. Please try again.",
    ],
    [
      "an empty prompt",
      ({ onMessage }) =>
        onMessage({ type: "generate_prompt", status: "completed", prompt: "" }),
      "No prompt text was generated. Please try again.",
    ],
  ])("keeps the reason of %s in the drawer", async (_, fail, reason) => {
    await generate();
    act(() => fail(lastRun()));

    expect(await screen.findByRole("alert")).toHaveTextContent(reason);
    expect(said()).toEqual([reason]);
    expect(screen.getByRole("textbox")).toHaveValue(DESCRIPTION);
  });

  it("takes the reason away on a retry with the same description", async () => {
    await generate();
    act(() => lastRun().onClose({ code: 1006 }));
    await screen.findByRole("alert");

    fireEvent.click(screen.getByRole("button", { name: "Generate" }));
    await waitFor(() =>
      expect(mocks.runPromptOverSocket).toHaveBeenCalledTimes(2),
    );
    expect(lastRun().payload.statement).toBe(DESCRIPTION);
    expect(screen.queryByRole("alert")).toBeNull();
    act(() =>
      lastRun().onMessage({
        type: "generate_prompt",
        status: "completed",
        prompt: "You answer refund questions.",
      }),
    );
    expect(
      await screen.findByRole("button", { name: "Continue" }),
    ).toBeEnabled();
    expect(screen.queryByRole("alert")).toBeNull();
  });

  it("forgets the reason when the drawer closes", async () => {
    await generate();
    act(() => lastRun().onClose({ code: 1006 }));
    await screen.findByRole("alert");

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.click(await screen.findByRole("button", { name: "Confirm" }));
    await waitFor(() =>
      expect(screen.queryByText(/Connection closed before/)).toBeNull(),
    );
  });
});
