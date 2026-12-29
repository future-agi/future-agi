/* eslint-disable react/prop-types */
import React from "react";
import { beforeEach, describe, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen, waitFor } from "src/utils/test-utils";
import GeneratePromptDrawer from "../GeneratePromptDrawer";

const mocks = vi.hoisted(() => ({
  runPromptOverSocket: vi.fn(),
}));

vi.mock(
  "src/sections/workbench/createPrompt/hooks/usePromptStreamUrl",
  () => ({
    usePromptStreamUrl: () => "ws://localhost:8000/ws/prompt-stream/?token=tok",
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

// Show the text of the active stage at once, without the typing animation.
vi.mock("src/components/PromptLoadingStages/PromptLoadingStages", () => ({
  default: ({ stage, stages }) => stages[stage]?.text ?? "Unknown stage",
}));

vi.mock("src/components/ReactMarkdownWithHighlight", () => ({
  default: ({ content }) => content,
}));

function renderDrawer() {
  render(
    <GeneratePromptDrawer
      open
      onClose={vi.fn()}
      promptFor={0}
      onApplyPrompt={vi.fn()}
      allColumns={[]}
    />,
  );
}

async function generate(description, run) {
  const textarea = screen.getByPlaceholderText("Describe your task...");
  fireEvent.change(textarea, { target: { value: description } });
  fireEvent.submit(textarea.closest("form"));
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

    fireEvent.click(screen.getByRole("button", { name: "Cancel" }));
    fireEvent.click(screen.getByRole("button", { name: "Confirm" }));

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
});
