/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import GeneratePromptDrawer from "../GeneratePromptDrawer";

const STREAM_URL = "ws://localhost:8000/ws/prompt-stream/?token=tok";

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

vi.mock("notistack", async (importOriginal) => {
  const actual = await importOriginal();
  return {
    ...actual,
    enqueueSnackbar: (...args) => mocks.enqueueSnackbar(...args),
  };
});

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

// Show the text of the active stage at once, without the typing animation.
vi.mock("src/components/PromptLoadingStages/PromptLoadingStages", () => ({
  default: ({ stage, stages }) => stages[stage]?.text ?? "Unknown stage",
}));

vi.mock("src/components/ReactMarkdownWithHighlight", () => ({
  default: ({ content }) => content,
}));

function renderDrawer() {
  return render(
    <GeneratePromptDrawer
      open
      onClose={vi.fn()}
      promptFor={0}
      onApplyPrompt={vi.fn()}
      allColumns={[]}
    />,
  );
}

function submitDescription(description) {
  const textarea = screen.getByPlaceholderText("Describe your task...");
  fireEvent.change(textarea, { target: { value: description } });
  fireEvent.submit(textarea.closest("form"));
}

function closeDrawer() {
  fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
  fireEvent.click(screen.getByRole("button", { name: "Confirm" }));
}

// Runs the callback, then lets the promise of the run it belongs to settle.
function settle(callback) {
  return act(async () => {
    callback();
    await new Promise((resolve) => setTimeout(resolve, 0));
  });
}

async function generate(description, run) {
  submitDescription(description);
  await waitFor(() => {
    expect(mocks.runPromptOverSocket).toHaveBeenCalledTimes(run);
  });
  const { onMessage } = mocks.runPromptOverSocket.mock.lastCall[0];
  return (frame) =>
    act(() =>
      onMessage({
        type: "generate_prompt",
        generation_id: `run-${run}`,
        status: "running",
        chunk: "",
        ...frame,
      }),
    );
}

describe("GeneratePromptDrawer progress", () => {
  beforeEach(() => {
    mocks.promptStreamUrl = STREAM_URL;
    mocks.enqueueSnackbar.mockReset();
    mocks.runPromptOverSocket.mockReset();
    mocks.runPromptOverSocket.mockImplementation(() => ({ close: vi.fn() }));
  });

  it("shows a separate message for each stage the server reports", async () => {
    renderDrawer();
    const send = await generate("Write a triage prompt", 1);
    expect(
      screen.getByText("Analyzing your prompt description..."),
    ).toBeInTheDocument();

    send({ current_activity: "analyze_prompt_description" });
    expect(screen.getByText("Gathering requirement...")).toBeInTheDocument();

    send({ current_activity: "generate_initial_prompt" });
    expect(screen.getByText("Generating your prompt...")).toBeInTheDocument();
  });

  it("starts a new run without text streamed by a closed run", async () => {
    renderDrawer();
    const send = await generate("Write a triage prompt", 1);
    send({
      current_activity: "generate_initial_prompt",
      chunk: "First draft",
    });
    expect(screen.getByText("First draft")).toBeInTheDocument();

    closeDrawer();

    const sendNext = await generate("Write a summary prompt", 2);
    expect(screen.queryByText("First draft")).not.toBeInTheDocument();
    expect(
      screen.getByText("Analyzing your prompt description..."),
    ).toBeInTheDocument();

    sendNext({
      current_activity: "generate_initial_prompt",
      chunk: "Second draft",
    });
    expect(screen.getByText("Second draft")).toBeInTheDocument();
  });

  it.each([
    ["close", ({ onClose }) => onClose({ code: 1000 })],
    [
      "permission close",
      ({ onClose }) => onClose({ code: 4003, reason: "Permission denied" }),
    ],
    ["connection error", ({ onError }) => onError(new Event("error"))],
    [
      "streamed text",
      ({ onMessage }) =>
        onMessage({
          type: "generate_prompt",
          status: "running",
          current_activity: "generate_initial_prompt",
          chunk: "First draft",
        }),
    ],
    [
      "finished prompt",
      ({ onMessage }) =>
        onMessage({
          type: "generate_prompt",
          status: "completed",
          prompt: "First prompt",
        }),
    ],
    [
      "error message",
      ({ onMessage }) =>
        onMessage({
          type: "generate_prompt",
          status: "error",
          error: "Generation failed",
        }),
    ],
  ])("keeps the current run on a late %s of a closed run", async (_, emit) => {
    renderDrawer();
    await generate("Write a triage prompt", 1);
    const closedRun = mocks.runPromptOverSocket.mock.lastCall[0];
    closeDrawer();

    const send = await generate("Write a summary prompt", 2);
    send({
      current_activity: "generate_initial_prompt",
      chunk: "Second draft",
    });
    await settle(() => emit(closedRun));

    expect(screen.getByText("Second draft")).toBeInTheDocument();
    expect(
      screen.queryByPlaceholderText("Describe your task..."),
    ).not.toBeInTheDocument();
    expect(mocks.enqueueSnackbar).not.toHaveBeenCalled();

    send({
      current_activity: "generate_initial_prompt",
      chunk: " continued",
    });
    expect(screen.getByText("Second draft continued")).toBeInTheDocument();
  });

  it("returns to the form when the socket of the current run closes", async () => {
    renderDrawer();
    await generate("Write a triage prompt", 1);
    const closedRun = mocks.runPromptOverSocket.mock.lastCall[0];
    closeDrawer();

    const send = await generate("Write a summary prompt", 2);
    const currentRun = mocks.runPromptOverSocket.mock.lastCall[0];
    send({
      current_activity: "generate_initial_prompt",
      chunk: "Second draft",
    });
    await settle(() => closedRun.onClose({ code: 1000 }));
    await settle(() => currentRun.onClose({ code: 1006 }));

    expect(screen.queryByText("Second draft")).not.toBeInTheDocument();
    expect(
      screen.getByPlaceholderText("Describe your task..."),
    ).toBeInTheDocument();
  });

  it.each([
    ["resolves", ({ resolve }) => resolve(STREAM_URL)],
    ["fails", ({ reject }) => reject(new Error("Network error"))],
  ])(
    "keeps the current run when the stream URL of a closed run %s late",
    async (_, finish) => {
      let pendingUrl;
      const getStreamUrl = vi
        .fn()
        .mockImplementationOnce(
          () =>
            new Promise((resolve, reject) => {
              pendingUrl = { resolve, reject };
            }),
        )
        .mockImplementation(async () => STREAM_URL);
      mocks.promptStreamUrl = getStreamUrl;

      renderDrawer();
      submitDescription("Write a triage prompt");
      await waitFor(() => {
        expect(getStreamUrl).toHaveBeenCalledTimes(1);
      });
      closeDrawer();

      const send = await generate("Write a summary prompt", 1);
      send({
        current_activity: "generate_initial_prompt",
        chunk: "Second draft",
      });
      await settle(() => finish(pendingUrl));

      expect(screen.getByText("Second draft")).toBeInTheDocument();
      expect(mocks.runPromptOverSocket).toHaveBeenCalledTimes(1);
      expect(mocks.enqueueSnackbar).not.toHaveBeenCalled();
    },
  );

  it.each([
    ["resolves", ({ resolve }) => resolve(STREAM_URL)],
    ["fails", ({ reject }) => reject(new Error("Network error"))],
  ])("opens no socket when the URL %s after unmount", async (_, finish) => {
    let pendingUrl;
    const getStreamUrl = vi.fn(
      () =>
        new Promise((resolve, reject) => {
          pendingUrl = { resolve, reject };
        }),
    );
    mocks.promptStreamUrl = getStreamUrl;

    const { unmount } = renderDrawer();
    submitDescription("Write a triage prompt");
    await waitFor(() => {
      expect(getStreamUrl).toHaveBeenCalledTimes(1);
    });
    unmount();
    await settle(() => finish(pendingUrl));

    expect(mocks.runPromptOverSocket).not.toHaveBeenCalled();
    expect(mocks.enqueueSnackbar).not.toHaveBeenCalled();
  });
});
